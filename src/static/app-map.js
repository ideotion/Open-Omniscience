/* app-map.js — world map and offline datasets

   The ooMap choropleth with its lenses and signal layers, the temporal map, the
   region and folder pickers, and the offline datasets reached beside them: wiki
   dumps, pages and tracked changes, OSM regions, and the official-statistics panels.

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
    // ======================= THE PROJECTION SEAM ======================= //
    // ONE projection for every map surface in this app (maintainer ruling Q801,
    // 2026-09-15): Equal Earth, an EQUAL-AREA pseudocylindrical projection. There
    // is no projection toggle and there is no second projection anywhere -- every
    // lon/lat that reaches a screen goes through `project()` below, so two surfaces
    // cannot drift into drawing the same coordinate in two places.
    //
    // WHY EQUAL-AREA: this app draws CHOROPLETHS. An area-distorting projection
    // makes a high-latitude country's fill look like more evidence than an
    // equatorial one carrying the same number -- the projection would be silently
    // editing the data. Equal Earth preserves relative area exactly, so a fill's
    // size is never an argument the data did not make. (The app was previously
    // plate carree, which stretches area by 1/cos(lat) -- Greenland at ~5x.)
    //
    // COEFFICIENTS -- CONFIRMED, not remembered. Bojan Savric, Tom Patterson &
    // Bernhard Jenny (2018), "The Equal Earth map projection", International
    // Journal of Geographical Information Science, DOI 10.1080/13658816.2018.1504949.
    // Verified 2026-09-16 against TWO independent published reference
    // implementations, which agree exactly:
    //   * OSGeo PROJ, src/projections/eqearth.cpp (the reference port; the
    //     ellipsoidal equations were added by Savric, a co-author of the paper)
    //   * d3-geo, src/projection/equalEarth.js
    // EE_Y_MAX below is computed from the polynomial rather than transcribed, and
    // reproduces PROJ's own documented MAX_Y (1.3173627591574) to 1.3e-14.
    const EE_A1 = 1.340264, EE_A2 = -0.081106, EE_A3 = 0.000893, EE_A4 = 0.003796;
    const EE_M = Math.sqrt(3) / 2;
    const EE_ITER = 12, EE_EPS = 1e-12;            // Newton budget, as PROJ and d3 use

    // The projection plane, in its own units, before any scaling to pixels.
    function _eeFwd(lonDeg, latDeg) {
      const lam = Number(lonDeg) * Math.PI / 180, phi = Number(latDeg) * Math.PI / 180;
      const psi = Math.asin(EE_M * Math.sin(phi));
      const p2 = psi * psi, p6 = p2 * p2 * p2;
      return {
        x: lam * Math.cos(psi) / (EE_M * (EE_A1 + 3 * EE_A2 * p2 + p6 * (7 * EE_A3 + 9 * EE_A4 * p2))),
        y: psi * (EE_A1 + EE_A2 * p2 + p6 * (EE_A3 + EE_A4 * p2)),
      };
    }
    const EE_X_MAX = Math.PI / (EE_M * EE_A1);     // x at lon 180, lat 0 -- the widest point
    const EE_Y_MAX = _eeFwd(0, 90).y;              // y at the pole

    // THE MAP BOX IS THE PROJECTION'S OWN ASPECT, never a chosen rectangle: 720 x
    // 350.44 (2.0546:1). Deriving MAP_H instead of writing it down means the box
    // cannot drift away from the projection it is drawing.
    const MAP_W = 720;
    const MAP_H = MAP_W * EE_Y_MAX / EE_X_MAX;
    const MAP_ASPECT = EE_X_MAX / EE_Y_MAX;
    let MAP_VB = {x: 0, y: 0, w: MAP_W, h: MAP_H};
    const MAP_MIN_W = 40;                          // tightest zoom, in projection units;
                                                   // the minor axis follows MAP_ASPECT

    // THE SEAM. lon/lat degrees -> {x, y} in the [0,MAP_W] x [0,MAP_H] box, y
    // increasing SOUTHWARD (SVG convention, as the old plate-carree pair did).
    // PURE and VIEW-INDEPENDENT: it reads no zoom, pan or viewBox state, which is
    // the precondition the cheap focus-redraw path relies on (see _ooSignalLayer)
    // and which tests/oomap_focus_redraw_node_test.js pins.
    function project(lon, lat) {
      const p = _eeFwd(lon, lat);
      return {
        x: (p.x + EE_X_MAX) / (2 * EE_X_MAX) * MAP_W,
        y: (EE_Y_MAX - p.y) / (2 * EE_Y_MAX) * MAP_H,
      };
    }

    // The inverse. NO CALLER YET, and that is stated rather than left to be discovered:
    // nothing in this app converts a screen point back to lon/lat today (the plate carree
    // it replaced had no inverse either), so this ships as part of the seam's contract for
    // the surfaces the briefs put next on it -- a pointer read-out and click-to-drill on
    // the wiki map layer (S04-09). It is fully exercised by round trip in
    // tests/map_projection_node_test.js, which is what stops an unused function from
    // quietly rotting; it is NOT evidence that anything draws with it.
    // Equal Earth has NO closed-form inverse: y is a 9th-degree polynomial in the parametric
    // angle, so the angle is recovered by Newton-Raphson (the same iteration, budget
    // and convergence test both reference implementations use). Verified by ROUND
    // TRIP rather than by a formula rule -- project(unproject(p)) must return p.
    function unproject(px, py) {
      const x = (Number(px) / MAP_W) * 2 * EE_X_MAX - EE_X_MAX;
      const y = EE_Y_MAX - (Number(py) / MAP_H) * 2 * EE_Y_MAX;
      let l = Math.max(-EE_Y_MAX, Math.min(EE_Y_MAX, y));
      for (let i = 0; i < EE_ITER; i++) {
        const l2 = l * l, l6 = l2 * l2 * l2;
        const f = l * (EE_A1 + EE_A2 * l2 + l6 * (EE_A3 + EE_A4 * l2)) - y;
        const fp = EE_A1 + 3 * EE_A2 * l2 + l6 * (7 * EE_A3 + 9 * EE_A4 * l2);
        const d = f / fp;
        l -= d;
        if (Math.abs(d) < EE_EPS) break;
      }
      const l2 = l * l, l6 = l2 * l2 * l2;
      const lam = EE_M * x * (EE_A1 + 3 * EE_A2 * l2 + l6 * (7 * EE_A3 + 9 * EE_A4 * l2)) / Math.cos(l);
      const s = Math.sin(l) / EE_M;
      return {
        lon: lam * 180 / Math.PI,
        lat: Math.asin(Math.max(-1, Math.min(1, s))) * 180 / Math.PI,
      };
    }

    // THE GRATICULE, drawn through the seam -- ONE builder for every surface that
    // draws one, so two maps cannot come to disagree about where a meridian runs
    // (invariant #16's "the rules must not be re-derived per surface", applied to
    // geometry). In Equal Earth a PARALLEL is straight but SHORTER toward the poles,
    // while a MERIDIAN is genuinely CURVED -- so meridians are sampled, never drawn
    // as a straight line between their endpoints, which would be a fabricated shape.
    function _mapGraticule(step, stroke) {
      const sw = stroke || "0.3";
      let out = "";
      for (let lon = -180; lon <= 180; lon += step) {
        const pts = [];
        for (let lat = -90; lat <= 90; lat += 3) pts.push(project(lon, lat));
        out += `<polyline points="${pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ")}" `
          + `fill="none" stroke="var(--border)" stroke-width="${sw}"/>`;
      }
      for (let lat = -90; lat <= 90; lat += step) {
        const a = project(-180, lat), b = project(180, lat);
        out += `<line x1="${a.x.toFixed(1)}" y1="${a.y.toFixed(1)}" x2="${b.x.toFixed(1)}" y2="${b.y.toFixed(1)}" `
          + `stroke="var(--border)" stroke-width="${sw}"/>`;
      }
      return out;
    }

    // The projected outline of the whole sphere. Equal Earth's world is a lens, not
    // a rectangle, so the corners of the box are NOT map -- painting them as map
    // would invent ocean where the projection has none. Drawn first, beneath
    // everything, as the sea.
    function _mapSphere() {
      const pts = [];
      for (let lat = -90; lat <= 90; lat += 3) pts.push(project(-180, lat));
      for (let lat = 90; lat >= -90; lat -= 3) pts.push(project(180, lat));
      return `<path d="M${pts.map(p => `${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join("L")}Z" `
        + `fill="var(--panel2)" stroke="var(--border)" stroke-width="0.4"/>`;
    }

    function applyVB() {
      const svg = document.getElementById("oo-map");
      if (svg) svg.setAttribute("viewBox", `${MAP_VB.x} ${MAP_VB.y} ${MAP_VB.w} ${MAP_VB.h}`);
    }
    function zoomMap(f) {
      const cx = MAP_VB.x + MAP_VB.w/2, cy = MAP_VB.y + MAP_VB.h/2;
      MAP_VB.w = Math.min(MAP_W, Math.max(MAP_MIN_W, MAP_VB.w * f));
      MAP_VB.h = Math.min(MAP_H, Math.max(MAP_MIN_W / MAP_ASPECT, MAP_VB.h * f));
      MAP_VB.x = cx - MAP_VB.w/2; MAP_VB.y = cy - MAP_VB.h/2;
      applyVB();
    }
    function resetMap() { MAP_VB = {x: 0, y: 0, w: MAP_W, h: MAP_H}; applyVB(); }

    function buildMapSvg(cities, citiesSkipped) {
      const placed = cities.filter(c => c.lat != null && c.lon != null);
      // graticule every 30 degrees, through the ONE seam (curved meridians)
      const grid = _mapGraticule(30, "0.3");
      const maxM = Math.max(1, ...placed.map(c => (c.top||[]).reduce((s,t)=>s+t.mentions,0)));
      const dots = placed.map(c => {
        const _p = project(c.lon, c.lat), x = _p.x.toFixed(1), y = _p.y.toFixed(1);
        const m = (c.top||[]).reduce((s,t)=>s+t.mentions,0);
        const r = (1.5 + 4*Math.sqrt(m/maxM)).toFixed(1);
        const terms = (c.top||[]).map(t=>t.term+" "+t.mentions).join(", ");
        return `<g><circle cx="${x}" cy="${y}" r="${r}" fill="var(--accent)" fill-opacity="0.75"
            title="${esc(c.name)}${c.country?" ("+esc(ooCountryCode(c.country))+" — "+esc(ooCountryName(c.country, c.country))+")":""}: ${esc(terms)}"></circle>
          <text x="${x}" y="${(y-Number(r)-1).toFixed(1)}" fill="var(--fg)" font-size="4" text-anchor="middle">${esc(c.name)}</text></g>`;
      }).join("");
      if (!placed.length)
        // Row 347: plain whole-node English, so the i18n walker translates it and
        // re-translates it on a live language switch. A city list the server SKIPPED
        // (partial) is not an empty one, and says so.
        return citiesSkipped
          ? `<div class="muted">The city list was not computed this time, so no city is drawn: that is not the same as no city being mentioned.</div>`
          : `<div class="muted">No cities placed yet: no mention in this window comes from a source whose city is in the map's city list.</div>`;
      return `<svg id="oo-map" viewBox="0 0 ${MAP_W} ${MAP_H.toFixed(2)}" width="100%" style="max-width:${MAP_W}px;border:1px solid var(--border);border-radius:8px;cursor:grab;aspect-ratio:${MAP_ASPECT.toFixed(4)}">
        ${_mapSphere()}${grid}${dots}</svg>`;
    }

    function wireMapDrag() {
      const svg = document.getElementById("oo-map");
      if (!svg) return;
      let dragging = false, sx = 0, sy = 0;
      svg.addEventListener("mousedown", e => { dragging = true; sx = e.clientX; sy = e.clientY; svg.style.cursor = "grabbing"; });
      window.addEventListener("mouseup", () => { dragging = false; if (svg) svg.style.cursor = "grab"; });
      svg.addEventListener("mousemove", e => {
        if (!dragging) return;
        const rect = svg.getBoundingClientRect();
        MAP_VB.x -= (e.clientX - sx) * MAP_VB.w / rect.width;
        MAP_VB.y -= (e.clientY - sy) * MAP_VB.h / rect.height;
        sx = e.clientX; sy = e.clientY; applyVB();
      });
    }

    // ============================ ooMap ================================ //
    // Universal CHOROPLETH world map (no deps, like ooChart/ooSubtabs). Colours
    // each country POLYGON by a measured data dimension on a sequential scale,
    // with in-map zoom/pan, a legend, honest no-data, and a centroid POINT
    // fallback for territories the 50m geometry has no polygon for
    // (a point, never an invented border). Draws through the ONE projection seam
    // (project(), Equal Earth). Maintainer rulings 2026-06-18 and Q801 2026-09-15.
    // Localised COUNTRY name from an ISO-2 code via the browser's CLDR data
    // (Intl.DisplayNames) — accurate in every locale, no translation tables. Falls
    // back to the supplied English name / the code. Reusable wherever the UI shows
    // a country as a NAME (the map, the Sources table); code-only surfaces (FR/US)
    // stay as their language-neutral codes.
    const _ooRegionDN = {};
    function ooRegionName(code, fallback) {
      // ALPHA-2 IS DERIVED, NEVER ASSUMED (ruling Q301 step 1). Every surface now
      // shows alpha-3, and `Intl.DisplayNames({type:"region"})` accepts alpha-2 and
      // M49 ONLY -- handed `FRA` it does not throw, it returns `FRA`, so the miss is
      // silent and reads as "CLDR has no name for this country". `ooCountryAlpha2`
      // (app-core.js) is the one place a code changes shape; this call is what lets
      // the ~30 existing call sites keep passing whatever form they hold.
      const src = (code || "").trim();
      if (!src) return fallback || "";
      const a2 = (typeof ooCountryAlpha2 === "function") ? ooCountryAlpha2(src) : "";
      const cc = (a2 || src).toUpperCase();
      if (!cc) return fallback || "";
      // THE LAST RESORT IS A DISPLAY CODE, NOT `cc`. `cc` is the alpha-2 this
      // function derived for CLDR's benefit; printing it when CLDR has no name
      // would put a two-letter code on a screen of three-letter ones, in the one
      // case nobody looks at -- which is how the old shape survived the sweep.
      const _dispCC = () => ((typeof ooCountryCode === "function") ? ooCountryCode(src) : "") || cc;
      const lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      try {
        if (!_ooRegionDN[lang]) _ooRegionDN[lang] = new Intl.DisplayNames([lang], { type: "region" });
        return _ooRegionDN[lang].of(cc) || fallback || _dispCC();
      } catch { return fallback || _dispCC(); }
    }
    // The language analog (field test 2026-06-19 #52/#53, THEME-4): show the full
    // language NAME in the current UI locale via the browser's own CLDR data, instead
    // of a bare 2-letter code (e.g. "fr" -> "French" / "Français" / "Französisch"),
    // EXCEPT the top status-bar flag/code. Per-locale cached; degrades to the code on
    // an unknown/structurally-invalid tag. Re-derives on oo:langchange (same as names).
    const _ooLangDN = {};
    function ooLangName(code, fallback) {
      // The language twin of the derivation above (Q306 = b). `Intl.DisplayNames
      // ({type:"language"})` wants a BCP-47 tag, so a 639-2/3 code (`fra`) comes
      // straight back unchanged -- the same silent miss. `ooLangStorage` returns ""
      // for a 639-3 code with no 639-1 equivalent (`pcm`, `yue`, `tet` are real
      // catalogue values), and the original is then tried as-is: some of those ARE
      // valid BCP-47 subtags, so asking is strictly better than refusing.
      const src = (code || "").trim();
      if (!src) return fallback || "";
      const lc = ((typeof ooLangStorage === "function") ? ooLangStorage(src) : "") || src;
      // Same rule as the region twin: `lc` is the 639-1 tag derived for CLDR, so it
      // is the wrong thing to print when CLDR has no name for it.
      const _dispLC = () => ((typeof ooLangCode === "function") ? ooLangCode(src) : "") || lc;
      const ui = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      try {
        if (!_ooLangDN[ui]) _ooLangDN[ui] = new Intl.DisplayNames([ui], { type: "language" });
        return _ooLangDN[ui].of(lc) || fallback || _dispLC();
      } catch { return fallback || _dispLC(); }
    }

    // Server-side folder picker (field test 2026-06-22 #8: "Browse buttons, never
    // manual path typing"). Lists subdirectories via /api/fs/list (folders only,
    // never file names) so the user can pick a backup destination / .eml import
    // folder ON THIS MACHINE without typing the path. Writes the chosen absolute
    // path into the given input. Listeners are addEventListener (no inline onclick).
    let _fpState = { inputId: null, requireWritable: false, current: null };
    async function ooFolderPicker(inputId, requireWritable) {
      _fpState = { inputId, requireWritable: !!requireWritable, current: null };
      const inp = $(inputId);
      await _fpNav((inp && inp.value || "").trim() || null);
      const dlg = $("folder-picker");
      if (dlg && dlg.showModal) dlg.showModal();
    }
    async function _fpNav(path) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      let d;
      try {
        d = await api("/api/fs/list?show_hidden=false" + (path ? "&path=" + encodeURIComponent(path) : ""));
      } catch (e) {
        $("fp-list").innerHTML = `<div class="muted" style="padding:10px">${esc(e.message)}</div>`;
        return;
      }
      _fpState.current = d.path;
      // A path and a folder name are LEFT-TO-RIGHT data (the 2026-09-27 re-walk, J-2):
      // inside the Arabic dialog the path's leading slash was drawn at the far end, and
      // "202609271124_OpenOmniscience_Backup_2" read "OpenOmniscience_Backup_2_2026…" --
      // a dated export that does not exist on disk, on the screen that lists earlier
      // exports. Each rides an LTR <bdi>, so it keeps its own order while the line keeps
      // the dialog's alignment. overflow-wrap:anywhere on the rows (J-4): an
      // underscore-joined name has no break opportunity, so at 375 px it ran into the
      // list's sideways scroll and two same-minute exports read identically.
      $("fp-path").innerHTML = `<bdi dir="ltr">${esc(d.path)}</bdi>`;
      const rows = [];
      if (d.parent) rows.push(`<div class="fp-row" data-path="${esc(d.parent)}" style="padding:6px 10px;cursor:pointer;border-bottom:1px solid var(--line)">⬆ <span data-fp-parent></span></div>`);
      for (const e of (d.entries || [])) rows.push(`<div class="fp-row" data-path="${esc(e.path)}" style="padding:6px 10px;cursor:pointer;border-bottom:1px solid var(--line);overflow-wrap:anywhere">📁 <bdi dir="ltr">${esc(e.name)}</bdi></div>`);
      if (!(d.entries || []).length) rows.push(`<div class="muted" style="padding:10px" data-fp-empty></div>`);
      $("fp-list").innerHTML = rows.join("");
      // Row 372(b): the two chrome lines are drawn live, so a language switch redraws them (the rows keep their listeners).
      const fpParent = $("fp-list").querySelector("[data-fp-parent]");
      if (fpParent) ooLive(fpParent, () => t("Parent folder"));
      const fpEmpty = $("fp-list").querySelector("[data-fp-empty]");
      if (fpEmpty) ooLive(fpEmpty, () => t("No sub-folders here."));
      $("fp-list").querySelectorAll(".fp-row").forEach(el => el.addEventListener("click", () => _fpNav(el.dataset.path)));
      const useBtn = $("fp-use");
      const blocked = _fpState.requireWritable && d.writable === false;
      if (useBtn) useBtn.disabled = !!blocked;
      const truncated = !!d.truncated;
      ooLive($("fp-note"), () => (blocked
        ? t("This folder is not writable — pick another for a backup destination.")
        : (truncated ? t("Showing the first folders only.") : "")));
    }
    function ooFolderPickerUse() {
      const inp = $(_fpState.inputId);
      if (inp && _fpState.current) { inp.value = _fpState.current; inp.dispatchEvent(new Event("change")); }
      const dlg = $("folder-picker");
      if (dlg) dlg.close();
    }

    let _ooMapGeo = null;                            // cached world_countries.json
    async function _ooMapGeoLoad() {
      if (_ooMapGeo !== null) return _ooMapGeo;
      try { const r = await fetch("/static/world_countries.json"); _ooMapGeo = r.ok ? await r.json() : false; }
      catch { _ooMapGeo = false; }                   // absent -> honest "unavailable", never an error
      return _ooMapGeo;
    }
    // ===================== CONTESTED AREAS + WORLDVIEWS ===================== //
    // RULINGS Q826 and Q803 (2026-09-15): every disputed area is rendered CONTESTED
    // showing BOTH claims, NEVER a silent pick -- and the user can switch worldview to
    // see how the conventions differ, rather than being handed one as if it were the
    // world. A map that quietly assigns Crimea, Aksai Chin or Western Sahara is making
    // a political claim in the app's voice; this app does not do that anywhere else.
    //
    // THE DATA ANSWERS THE QUESTION; WE DO NOT. Natural Earth's breakaway/disputed
    // layer records an assignment PER POINT OF VIEW on each polygon, so both the claim
    // list and the per-worldview attribution are read out of the asset
    // (scripts/build_disputed_areas.py). Nothing here is hand-curated, and an area the
    // asset does not carry is simply not drawn -- never invented.
    let _ooMapDisputed = null;                       // cached world_disputed.json
    async function _ooMapDisputedLoad() {
      if (_ooMapDisputed !== null) return _ooMapDisputed;
      try {
        const r = await fetch("/static/world_disputed.json");
        _ooMapDisputed = r.ok ? await r.json() : false;
      } catch { _ooMapDisputed = false; }            // absent -> no layer, never an error
      return _ooMapDisputed;
    }

    // ===================== OSM-DERIVED BOUNDARIES (0.5 row E) ===================== //
    // RULINGS Q802 (second half), Q314, Q804 [an ASSUMPTION at the sheet's default] and
    // Q816's "the vintage stated": countries and admin-1 regions cut from OpenStreetMap
    // by scripts/build_admin_boundaries.py, on the maintainer's machine. Both files are
    // OPERATOR-BUILT, so an install can hold neither: absent -> Natural Earth stays the
    // map, and the legend says which source drew the borders. Never a mixture presented
    // as one source -- the legend names both when OSM covers only some countries.
    let _ooMapOsmAdmin = null;                       // {admin0, admin1}, each a doc or false
    async function _ooMapOsmAdminLoad() {
      if (_ooMapOsmAdmin !== null) return _ooMapOsmAdmin;
      // Ask which files exist before asking for any (row 158): an install without the build is
      // working as designed, and each absent file used to be a 404 the browser logged as an error.
      // If the answer cannot be read, the files are asked for directly, as before.
      let installed = null;
      try {
        const r = await fetch("/api/geo/border-files");
        const d = r.ok ? await r.json() : null;
        if (d && Array.isArray(d.installed)) installed = new Set(d.installed);
      } catch { installed = null; }
      const get = async (name) => {
        if (installed && !installed.has(name)) return false;   // not installed: an answer, never a 404
        try { const r = await fetch("/static/" + name); return r.ok ? await r.json() : false; }
        catch { return false; }                      // absent -> Natural Earth, never an error
      };
      // THE WORLD FILE FIRST. scripts/split_admin_boundaries.py cuts each artifact into a small
      // world document (every country and region, simplified to what a world view draws) and a
      // detail file per country, fetched only when the view narrows to it (_ooLodAttach). Reading
      // the whole files instead took about 20 s and the first paint 26 to 36 s at full-build size,
      // to draw a fraction of what was parsed. A build without the split is read whole, as before.
      const layer = async (world, whole) => (await get(world)) || get(whole);
      let [admin0, admin1] = await Promise.all([
        layer("osm_borders/admin0.world.json", "osm_admin0.json"),
        layer("osm_borders/admin1.world.json", "osm_admin1.json")]);
      // The two layers describe ONE build (a country's regions are drawn inside its outline). Files
      // that name different data dates are never mixed: read both whole, which the server reads too.
      if (admin0 && admin1 && admin0.vintage !== admin1.vintage) {
        [admin0, admin1] = await Promise.all([get("osm_admin0.json"), get("osm_admin1.json")]);
      }
      _ooMapOsmAdmin = { admin0, admin1 };
      return _ooMapOsmAdmin;
    }

    // A country's DETAIL: its unsimplified rings (osm_borders/detail/<ALPHA3>.json) or its regions'
    // (<ALPHA3>.regions.json), one small file each, read from this install's own static files -- never
    // the network. The two layers are separate files so a view that draws countries only does not
    // download every region in sight. Parsed documents are kept so a revisit is free, in a cache
    // sized from the machine: what it protects is memory (parsed outlines cost far more than their
    // bytes), and a machine that reports more memory keeps more. A missing file is retried by the
    // next map, never remembered as missing for the session.
    const _ooMapDetailCache = new Map();             // template|a3 -> {p: Promise<doc|false>, n: vertices}
    let _ooMapDetailHeld = 0;                        // vertices held by entries still in the cache
    const OOMAP_DETAIL_TEMPLATE_ADMIN0 = "osm_borders/detail/{a3}.json";
    const OOMAP_DETAIL_TEMPLATE_ADMIN1 = "osm_borders/detail/{a3}.regions.json";
    function _ooLodDetailLoader(template, vintage) {
      if (template !== OOMAP_DETAIL_TEMPLATE_ADMIN0 && template !== OOMAP_DETAIL_TEMPLATE_ADMIN1) return null;   // only the paths the split writes
      const room = 1000000 * Math.max(2, Math.min(16, (typeof navigator !== "undefined" && navigator.deviceMemory) || 2));
      // A detail file counts only when it belongs to the world file in hand: the same build.
      const mine = (a3, doc) => (doc && doc.vintage === vintage && doc.a3 === a3 ? doc : false);
      return (a3) => {
        if (!/^[A-Z]{3}$/.test(a3)) return Promise.resolve(false);
        const key = template + "|" + a3;
        const hit = _ooMapDetailCache.get(key);
        if (hit) { _ooMapDetailCache.delete(key); _ooMapDetailCache.set(key, hit); return hit.p.then(d => mine(a3, d)); }
        const ent = { n: 0, p: null };
        const drop = () => { if (_ooMapDetailCache.get(key) === ent) _ooMapDetailCache.delete(key); return false; };
        ent.p = fetch("/static/" + template.replace("{a3}", () => a3)).then(r => r.ok ? r.json() : false)
          .then(doc => {
            if (!doc) return drop();
            ent.n = _ooRingsVertices((doc.country || {}).rings)
              + Object.values(doc.regions || {}).reduce((n, r) => n + _ooRingsVertices(r && r.rings), 0) || 0;
            if (_ooMapDetailCache.get(key) === ent) {        // an entry evicted while it loaded is not counted
              _ooMapDetailHeld += ent.n;
              for (const [k, e] of _ooMapDetailCache) {      // oldest first; never the newest
                if (_ooMapDetailHeld <= room || k === key) break;
                _ooMapDetailHeld -= e.n; _ooMapDetailCache.delete(k);
              }
            }
            return doc;
          }).catch(drop);                                    // a malformed file is a miss, never a stuck entry
        _ooMapDetailCache.set(key, ent);
        return ent.p.then(d => mine(a3, d));
      };
    }

    // THE PUBLISHED DISPLAY CAP for the region layer (Q822: "published level-of-detail
    // caps ... degrading, never to a frozen tab"). The build already fits every region
    // to its own vertex cap; this bounds what ONE map draws in total. Above it, every
    // ring is strided evenly (never a region dropped) and the legend says so.
    // THE BUDGET IS PER VIEW, NOT PER MAP: it bounds the vertices ONE layer draws in what is
    // in sight (regions and OSM countries each), because what it protects is SVG paint time.
    // The world view is strided to it; zooming in shrinks what is in sight, so the stride
    // falls back to 1 and the file's full detail is drawn (_ooLodAttach). Before that, the
    // stride was fixed for the whole map at load and no zoom ever sharpened it.
    const OOMAP_ADMIN1_VERTEX_CAP = 120000;
    // A view fetches country detail while what is in sight holds at most this many times the cap
    // at full size, per layer, and then draws it strided to the cap (a stride of at most this). What
    // it protects: the bytes fetched and parsed for one view (a layer at most 8 x 120,000 vertices,
    // about 20 MB from loopback), and the painting, which stays at the cap. Above it the world file
    // is what is drawn, and a continent-wide view holds only its own share of that file, so the
    // multiple is set high enough that a continent still draws from detail.
    const OOMAP_LOD_FETCH_MULT = 8;

    // Every step-th vertex of each ring; a ring too short to stride is kept whole, so no
    // region and no island vanishes.
    function _ooStrideRings(rings, step) {
      return step > 1
        ? (rings || []).map(ring => ring.length > 3 * step ? ring.filter((_, i) => i % step === 0) : ring)
        : rings;
    }
    function _ooRingsVertices(rings) {
      let n = 0;
      for (const r of rings || []) n += r.length;
      return n;
    }
    // The stride that fits `sizes` (vertex counts of what is in sight) into the budget.
    function _ooLodStep(sizes, budget) {
      let t = 0;
      for (const n of sizes) t += n;
      return t > budget ? Math.ceil(t / budget) : 1;
    }
    // Decimals of a map unit worth keeping at a view `w` units wide: enough that 0.1 of a
    // pixel on a ~1,200 px map survives. The whole map keeps one.
    function _ooLodDecimals(w) {
      if (!(w > 0) || w >= MAP_W * 0.999) return 1;
      return Math.max(1, Math.min(5, Math.ceil(-Math.log10(w / 12000))));
    }
    // The longitude/latitude box a view covers, padded, or null for the whole map. Equal
    // Earth is curved, so the view's rectangle is sampled on a grid and unprojected.
    function _ooLodViewBox(vb) {
      if (!vb || !(vb.w > 0) || vb.w >= MAP_W * 0.999) return null;
      let w = 180, e = -180, so = 90, n = -90;
      for (let i = 0; i <= 8; i++) for (let j = 0; j <= 8; j++) {
        const q = unproject(vb.x + vb.w * i / 8, vb.y + vb.h * j / 8);
        if (!isFinite(q.lon) || !isFinite(q.lat)) continue;
        w = Math.min(w, q.lon); e = Math.max(e, q.lon); so = Math.min(so, q.lat); n = Math.max(n, q.lat);
      }
      if (w > e || so > n) return null;
      const pad = Math.max(0.01, 0.08 * Math.max(e - w, n - so));
      return [w - pad, so - pad, e + pad, n + pad];
    }
    // One box per ring, so a country is in sight when a PART of it is: one box per country would put
    // Russia and the USA (which cross the antimeridian) in sight of every view and fetch their files.
    const _ooLodBoxes = new WeakMap();
    function _ooLodBoxesOf(rings) {
      let out = _ooLodBoxes.get(rings);
      if (out) return out;
      out = [];
      for (const ring of rings || []) {
        const b = [180, 90, -180, -90];
        for (const p of ring) {
          if (p[0] < b[0]) b[0] = p[0]; if (p[0] > b[2]) b[2] = p[0];
          if (p[1] < b[1]) b[1] = p[1]; if (p[1] > b[3]) b[3] = p[1];
        }
        out.push(b);
      }
      _ooLodBoxes.set(rings, out);
      return out;
    }
    function _ooLodHit(a, b) { return !(a[2] < b[0] || a[0] > b[2] || a[3] < b[1] || a[1] > b[3]); }

    // DETAIL FOLLOWS THE VIEW. On every view change (debounced) the outlines in sight are
    // redrawn at the detail the budget allows for what is in sight and the decimals the zoom
    // needs; the ones out of sight go back to the world view's outline. Either every outline in
    // sight, of BOTH layers, is drawn from the file's full detail (when each layer's full sizes fit
    // the fetch multiple and each country's detail has arrived) or every one is drawn from the world
    // file: never a mixture, because two neighbours simplified to different tolerances would part
    // along their shared border, and a region's coast would part from its country's. The detail
    // files are fetched here, for the countries in sight, only when their full detail would fit.
    // While a newcomer's file is on its way the outlines already drawn stay as they are, so a pan
    // never flashes the whole view coarse. Returns {view(vb), now(vb)}, or null when this map draws
    // no OSM-derived outline.
    function _ooLodAttach(host, svg) {
      const src = host._ooLodSrc;
      if (!src) return null;
      let feats = null, latest = null;           // latest: the newest view asked for, run or not
      let wasReady = false, wasSimplified = false;
      const collect = () => {
        const out = [];
        const feat = (layer, el, rings, a3, nFull, code, fullBoxes) => {
          const n = _ooRingsVertices(rings), full = nFull > n ? nFull : n;
          // In sight is decided on the boxes of the UNSIMPLIFIED rings (full_boxes): the world outline
          // can have lost an island the detail still has, and that island must be reachable.
          const boxes = Array.isArray(fullBoxes) && fullBoxes.length && fullBoxes.every(b => Array.isArray(b) && b.length === 4 && b.every(Number.isFinite))
            ? fullBoxes : _ooLodBoxesOf(rings);
          return { layer, el, rings, n, nFull: full, thin: full > n,
            a3: src.detail && src.detail[layer] && /^[A-Z]{3}$/.test(a3 || "") && full > n ? a3 : null,
            code, full: null, key: "", boxes };
        };
        svg.querySelectorAll("path[data-oomap-region]").forEach(el => {
          const code = el.getAttribute("data-oomap-region"), r = src.regions && src.regions[code];
          if (r && r.rings) out.push(feat("admin1", el, r.rings, r.country, r.full_vertices, code, r.full_boxes));
        });
        svg.querySelectorAll("path[data-iso]:not([data-oomap-region]):not([data-oomap-disputed])").forEach(el => {
          const c = src.countries && src.countries[el.getAttribute("data-iso")];
          if (c && c.rings) out.push(feat("admin0", el, c.rings, c.a3, c.nFull, "", c.fullBoxes));
        });
        // The contested areas share their vertices with the borders they sit on, so they are
        // redrawn on the SAME grid (and their `under` fill, the unlabelled path before them);
        // left on the world view's, the hatch would slide off a border that has sharpened.
        svg.querySelectorAll("path[data-oomap-disputed]").forEach(el => {
          const a = src.disputed && src.disputed[el.getAttribute("data-oomap-disputed")];
          if (!a || !a.rings) return;
          const prev = el.previousElementSibling;
          const under = prev && prev.tagName === "path" && !prev.attributes.getNamedItem("data-iso")
            && !prev.attributes.getNamedItem("data-oomap-region") && prev.getAttribute("d") === el.getAttribute("d") ? prev : null;
          out.push({ layer: "disputed", el, under, rings: a.rings, n: _ooRingsVertices(a.rings), key: "1" });
        });
        // Everything was drawn once at the world view's stride and one decimal; say so, so the
        // first view change redraws only what it must.
        for (const layer of ["admin0", "admin1"]) {
          const fs = out.filter(f => f.layer === layer);
          const k = "C:" + _ooLodStep(fs.map(f => f.n), OOMAP_ADMIN1_VERTEX_CAP) + ":1";
          fs.forEach(f => { f.key = k; });
        }
        return out;
      };
      const failed = new Set(), asked = new Set();        // "layer:A3" keys
      const ringsOf = (f, doc) => !doc ? null : f.layer === "admin0" ? (doc.country || {}).rings : ((doc.regions || {})[f.code] || {}).rings;
      const want = (layer, a3s) => {
        const load = src.detail && src.detail[layer];
        for (const a3 of a3s) {
          const k = layer + ":" + a3;
          if (!load || failed.has(k) || asked.has(k)) continue;
          asked.add(k);
          const done = (doc) => {
            asked.delete(k);                                 // a country that leaves the view can be asked for again
            if (host._ooLodCurrent !== lod) return;          // a re-render replaced this map
            if (!doc) failed.add(k);
            for (const f of feats) {
              if (f.layer !== layer || f.a3 !== a3) continue;
              const rings = ringsOf(f, doc);
              if (rings && rings.length) { f.full = rings; f.nFull = _ooRingsVertices(rings); }
              else { f.a3 = null; f.nFull = f.n; }             // no detail for it: the world outline is all there is
            }
            if (latest) run(latest);                         // the view NOW, not the one that asked
          };
          Promise.resolve().then(() => load(a3)).then(done, () => done(false));
        }
      };
      const run = (vb) => {
        if (!feats) feats = collect();
        const box = _ooLodViewBox(vb), dec = _ooLodDecimals(vb && vb.w);
        let simplified = false;
        const dKey = String(dec);
        for (const f of feats) {
          if (f.layer !== "disputed" || f.key === dKey) continue;
          const d = _ooMapPath(f.rings, dec);
          f.el.setAttribute("d", d);
          if (f.under) f.under.setAttribute("d", d);
          f.key = dKey;
        }
        const layers = ["admin0", "admin1"].map(layer => {
          const fs = feats.filter(f => f.layer === layer);
          const vis = box ? fs.filter(f => f.boxes.some(b => _ooLodHit(b, box))) : fs;
          // Detail is used for a view narrow enough that everything in sight holds at most
          // OOMAP_LOD_FETCH_MULT x the budget at full size.
          const fits = !!box && vis.reduce((n, f) => n + f.nFull, 0) <= OOMAP_ADMIN1_VERTEX_CAP * OOMAP_LOD_FETCH_MULT;
          const pending = fits ? vis.filter(f => f.a3 && !f.full && !failed.has(layer + ":" + f.a3)) : [];
          return { layer, fs, vis, fits, pending };
        });
        // ONE level for the whole view: both layers fit, and every country in sight has its detail.
        const allFit = layers.every(l => l.fits);
        const anyPending = layers.some(l => l.pending.length);
        if (allFit) for (const l of layers) if (l.pending.length) want(l.layer, new Set(l.pending.map(f => f.a3)));   // never for a view that will not use it
        const ready = allFit && !anyPending;
        const hold = allFit && anyPending && wasReady;      // keep what is drawn while the newcomer's file arrives
        for (const { fs, vis } of layers) {
          if (!hold) {
            const step = _ooLodStep(vis.map(f => ready && f.full ? f.nFull : f.n), OOMAP_ADMIN1_VERTEX_CAP);
            if (step > 1 || vis.some(f => f.thin && !(ready && f.full))) simplified = true;
            for (const f of vis) {
              const key = (ready && f.full ? "F:" : "C:") + step + ":" + dec;
              if (f.key === key) continue;
              f.el.setAttribute("d", _ooMapPath(_ooStrideRings(ready && f.full ? f.full : f.rings, step), dec));
              f.key = key;
            }
          }
          // What left the view goes back to the world view's outline: without this an outline
          // sharpened on the way in keeps every vertex it was given, and a few pans would grow
          // the DOM towards the whole file.
          const inSight = box ? new Set(vis) : new Set();
          for (const f of fs) if (!inSight.has(f)) f.full = null;      // its detail is the cache's to keep, not ours
          if (box && vis.length < fs.length) {
            const wStep = _ooLodStep(fs.map(f => f.n), OOMAP_ADMIN1_VERTEX_CAP), wKey = "C:" + wStep + ":1";
            for (const f of fs) {
              if (f.key === wKey || inSight.has(f)) continue;
              f.el.setAttribute("d", _ooMapPath(_ooStrideRings(f.rings, wStep), 1));
              f.key = wKey;
            }
          }
        }
        if (typeof host._ooOnLod === "function") host._ooOnLod();   // the selection outline follows the new `d`
        if (hold) simplified = wasSimplified; else { wasReady = ready; wasSimplified = simplified; }
        // The legend's hover says so only while something in sight is drawn thinner than the file.
        const lab = host.querySelector("[data-oomap-borders]");
        if (lab) {
          if (lab.dataset.baseTitle == null) lab.dataset.baseTitle = lab.getAttribute("title") || "";
          const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
          lab.setAttribute("title", lab.dataset.baseTitle + (simplified
            ? " " + t("Borders are drawn thinner than the file while a wide view is in sight; zoom in and they sharpen, up to the file's full detail.") : ""));
        }
      };
      // The timer lives on the host, so a re-render (which attaches anew) cancels the old one.
      clearTimeout(host._ooLodTimer);
      const lod = { view(vb) {
        clearTimeout(host._ooLodTimer);
        const v = latest = { x: vb.x, y: vb.y, w: vb.w, h: vb.h };
        host._ooLodTimer = setTimeout(() => { if (svg.isConnected !== false && host._ooLodCurrent === lod) run(v); }, 120);
      }, now(vb) { clearTimeout(host._ooLodTimer); run(latest = { x: vb.x, y: vb.y, w: vb.w, h: vb.h }); } };
      host._ooLodCurrent = lod;
      return lod;
    }

    // Regions shown or hidden: MODULE state, like the worldview, so every map agrees.
    let _ooMapRegionsOn = true;
    try { if (localStorage.getItem("oo.map.regions") === "off") _ooMapRegionsOn = false; }
    catch { /* private mode: the default stands */ }

    // A region's name in the reader's locale, from the data's own name:<lang> tag,
    // else the name OSM carries locally -- never a translation this app invented.
    function _ooAdmin1Name(r) {
      const lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      return (r.names && r.names[lang]) || r.name || "";
    }

    // The admin-1 LAYER: one outline per region, drawn over the country fills and under
    // the contested hatch. A region carries its COUNTRY's data-iso, so a click still
    // drills into the country (no admin-1 data is claimed here -- that is the region
    // choropleth's job), and its hover names the region, its code and how it was keyed.
    // REGION MODE (Q816, S3): when the caller measures REGIONS (`rv`, keyed ISO 3166-2 or
    // r<relation id>), each region is FILLED by its value through the same scale function
    // the country choropleth uses, and a region the data does not name is drawn with the
    // "no data" hatch -- a gap, never a zero. The layer is then the data, so it draws
    // whatever the Regions toggle says.
    function _ooAdmin1Layer(admin1, countryTitle, rv, fillFor, vlabel) {
      const regionMode = !!rv;
      if (!admin1 || !admin1.regions || (!_ooMapRegionsOn && !regionMode)) return { markup: "", shown: 0, strided: false };
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const regs = Object.entries(admin1.regions);
      const total = regs.reduce((n, [, r]) => n + (r.rings || []).reduce((m, ring) => m + ring.length, 0), 0);
      const step = total > OOMAP_ADMIN1_VERTEX_CAP ? Math.ceil(total / OOMAP_ADMIN1_VERTEX_CAP) : 1;
      let shown = 0;
      const markup = regs.map(([code, r]) => {
        const rings = _ooStrideRings(r.rings, step);
        const d = _ooMapPath(rings);
        if (!d) return "";
        shown++;
        const cc = (r.a2 || "").toLowerCase();
        const keyed = r.key === "iso3166-2" ? code
          : ooLabelText(t("OSM relation"), String(r.osm)) + " · " + t("no ISO 3166-2 code in OpenStreetMap");
        let ti, fill = "transparent";
        if (regionMode) {
          const v = rv[code], has = typeof v === "number" && isFinite(v);
          fill = has ? fillFor(v) : "url(#oomap-nodata)";
          ti = `${_ooAdmin1Name(r)} (${keyed}) — ${has ? vlabel(code, v) : t("no data")}`;
        } else {
          ti = `${_ooAdmin1Name(r)} (${keyed})${cc ? " · " + countryTitle(cc) : ""}`;
        }
        return `<path d="${d}" fill="${fill}" fill-rule="evenodd" stroke="var(--border)" stroke-width="0.35" `
          + `stroke-opacity="0.9" vector-effect="non-scaling-stroke" data-oomap-region="${esc(code)}"`
          + `${cc ? ` data-iso="${esc(cc)}"` : ""} title="${esc(ti)}"></path>`;
      }).join("");
      return { markup, shown, strided: step > 1 };
    }

    // Which source drew the borders, for the legend: a label and a hover that says
    // exactly how much of the map each source drew. The vintage is the OSM data's date.
    // `preview` is the offline-OSM overlay's borders ({n, date}), drawn from a downloaded region
    // in place of Natural Earth's: they are OpenStreetMap data too, so the legend says so and
    // states their date (0.6 gate, row 259) rather than crediting Natural Earth for them.
    function _ooBoundarySource(admin0, admin1, osmCountries, regionsShown, strided, neKept, preview) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const tfb = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const doc = osmCountries ? admin0 : (regionsShown ? admin1 : null);
      const pv = preview && preview.n > 0 ? preview : null;
      const pvLabel = pv ? " · " + _ooOsmPreviewDated(pv.date) : "";
      const pvTitle = !pv ? "" : " " + (pv.n === 1
        ? t("1 country drawn from the offline OSM preview, © OpenStreetMap contributors (ODbL 1.0).")
        : tfb("{n} countries drawn from the offline OSM preview, © OpenStreetMap contributors (ODbL 1.0).", { n: fmtNum(pv.n, 0) }));
      if (!doc) {
        return { label: t("Borders: Natural Earth 50m") + pvLabel,
          title: t("Country borders from Natural Earth 50m (public domain). OpenStreetMap-derived borders replace them once their files have been built.") + pvTitle };
      }
      // A PARTIAL cover is said on the surface, not only in the hover: most of a map
      // drawn by one source must never read as drawn by the other.
      const label = tfb("Borders: OpenStreetMap, as of {date}", { date: doc.vintage || "?" })
        + (neKept ? " · " + t("Natural Earth 50m elsewhere") : "") + pvLabel;
      const parts = [
        t("Borders drawn from OpenStreetMap data of the date shown, © OpenStreetMap contributors (ODbL 1.0)."),
        tfb("{n} countries from OpenStreetMap; every other country keeps its Natural Earth border.", { n: fmtNum(osmCountries, 0) }),
      ];
      if (admin1 && admin1.counts) {
        parts.push(tfb("{n} regions: {tagged} keyed by their ISO 3166-2 code, {fallback} by their OpenStreetMap relation id because OpenStreetMap carries no code for them.", {
          n: fmtNum(admin1.counts.regions || 0, 0), tagged: fmtNum(admin1.counts.tagged || 0, 0), fallback: fmtNum(admin1.counts.fallback || 0, 0) }));
      }
      if (strided) parts.push(t("Region outlines are simplified further for display on this map."));
      return { label, title: parts.join(" ") + pvTitle };
    }
    // The offline-OSM preview's date as the legend says it: the extract's own replication date,
    // or that the extract does not state one. Never today's date and never left out.
    function _ooOsmPreviewDated(date) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const tfd = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return /^\d{4}-\d{2}-\d{2}$/.test(String(date || ""))
        ? tfd("Offline OSM preview, as of {date}", { date })
        : t("Offline OSM preview, date not stated in the extract");
    }

    // THE RANKED TABLE (Q816, S3; the Observatory rule, invariant #31(c)): beside EVERY
    // choropleth, the data itself -- every area with a value, ranked, NEVER capped. The
    // map's colours are a picture of this table, not the other way round. Rows share a
    // rank when their values tie. The areas with no value are COUNTED under it (named in
    // the hover), never listed as zeros. A scroll box bounds its height; every row is in
    // the document, so find-in-page and a screen reader reach all of them.
    function _ooRankedTable(rows, noData, opts) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const tfr = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const sorted = rows.slice().sort((a, b) => b.value - a.value || String(a.label).localeCompare(String(b.label)));
      let rank = 0, prev = null;
      const body = sorted.map((r, i) => {
        if (prev === null || r.value !== prev) rank = i + 1;
        prev = r.value;
        return `<tr data-oomap-rank-row><td style="text-align:end;padding:2px 8px;color:var(--muted);font-variant-numeric:tabular-nums">${esc(fmtNum(rank, 0))}</td>`
          + `<td style="padding:2px 8px">${esc(r.label)}</td>`
          + `<td style="text-align:end;padding:2px 8px;font-variant-numeric:tabular-nums">${esc(r.text)}</td></tr>`;
      }).join("");
      const gap = noData.length
        ? `<div class="hint" style="margin-top:4px" title="${esc(noData.join(", "))}">${esc(noData.length === 1
            ? t("1 area with no data: hatched on the map, never counted as zero.")
            : tfr("{n} areas with no data: hatched on the map, never counted as zero.", { n: fmtNum(noData.length, 0) }))}</div>`
        : "";
      return `<details class="oomap-rank" open style="margin-top:8px">
        <summary style="cursor:pointer;font-size:12px" title="${esc(t("The full data behind the map: every area with a value, ranked, none left out. The colours are a picture of this table."))}">${esc(sorted.length === 1 ? t("Ranked table · 1 area with data") : tfr("Ranked table · {n} areas with data", { n: fmtNum(sorted.length, 0) }))}</summary>
        <div tabindex="0" role="region" aria-label="${esc(t("Ranked table"))}" style="max-height:320px;overflow:auto;border:1px solid var(--border);border-radius:6px;margin-top:4px">
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            <thead><tr><th scope="col" style="text-align:end;padding:2px 8px">${esc(t("Rank"))}</th>
              <th scope="col" style="text-align:start;padding:2px 8px">${esc(t("Area"))}</th>
              <th scope="col" style="text-align:end;padding:2px 8px">${esc(opts.label || t("Value"))}</th></tr></thead>
            <tbody>${body}</tbody>
          </table>
        </div>${gap}
      </details>`;
    }

    // The worldview in force. "contested" is the DEFAULT and assigns NOTHING: every
    // disputed area is drawn as contested and no claimant is preferred. See the
    // _ooWorldviewLabel note on why this, and not a national convention, is the default.
    const OOMAP_WORLDVIEW_DEFAULT = "contested";
    // OSM'S CONVENTION (Q803, 0.5 row L): the ruled DEFAULT once this install holds the
    // OSM-derived country file, and only then -- Natural Earth's de-facto policy is not
    // OSM's, so without that file the default stays the one that assigns nothing. Every
    // disputed area is STILL drawn contested with every claim (Q826); the convention
    // decides only which country the area is attributed to, read off OSM's own borders
    // at build time (`held_by`), and names its date.
    const OOMAP_WORLDVIEW_OSM = "osm";
    // The operator's own choice, or null when they never made one: the default is then
    // decided per render by what the install holds (_ooEffectiveWorldview).
    let _ooMapWorldview = null;
    try {
      const saved = localStorage.getItem("oo.map.worldview");
      if (saved) _ooMapWorldview = saved;
    } catch { /* private mode: the default stands */ }

    // OSM's convention as this install can show it: its date and its contested areas, or
    // null when the country file is absent, undated, or predates `held_by`.
    function _ooOsmConvention(admin0) {
      if (!admin0 || !Array.isArray(admin0.contested)) return null;
      if (!/^\d{4}-\d{2}-\d{2}$/.test(String(admin0.vintage || ""))) return null;
      if (admin0.contested.some(a => !Array.isArray(a.held_by))) return null;
      return { vintage: admin0.vintage, areas: admin0.contested };
    }
    // The worldview in force: the operator's choice when it can be shown, else OSM's
    // convention when the install holds it, else the one that assigns nothing. A saved
    // "osm" on an install without the file falls back rather than drawing nothing.
    function _ooEffectiveWorldview(saved, osmConv) {
      if (saved === OOMAP_WORLDVIEW_OSM) return osmConv ? OOMAP_WORLDVIEW_OSM : OOMAP_WORLDVIEW_DEFAULT;
      if (saved) return saved;
      return osmConv ? OOMAP_WORLDVIEW_OSM : OOMAP_WORLDVIEW_DEFAULT;
    }

    // Natural Earth keys its viewpoints by country except for Korea, whose "KO" is the
    // region KR. Everything else is already a valid CLDR region code, so the label
    // comes from the browser's own data rather than a translation table we maintain.
    const _OO_POV_REGION = { ko: "kr" };
    // Q308 for an <option>, which has no usable hover: the localised NAME with the
    // alpha-3 beside it, "Name (CODE)", like every other country picker. The code is
    // derived AFTER the KO -> KR mapping, or Korea's viewpoint would print `ko`.
    function _ooWorldviewLabel(code) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      if (code === "contested") return t("Contested (assign nothing)");
      if (code === "osm") {
        const tfv = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        const a0 = (typeof _ooMapOsmAdmin !== "undefined" && _ooMapOsmAdmin && _ooMapOsmAdmin.admin0) || {};
        return tfv("OpenStreetMap's convention, as of {date}", { date: a0.vintage || "?" });
      }
      if (code === "iso") return t("ISO / de jure");
      if (code === "tlc") return t("Natural Earth (de facto)");
      const region = _OO_POV_REGION[code] || code;
      const cc = ooCountryCode(region), name = ooCountryName(region, "");
      return name && name !== cc ? `${name} (${cc})` : (cc || ooRegionName(region));
    }
    // The picker's order: the three conventions first, in the data's own order, then
    // the country viewpoints by LOCALISED NAME (Q308) -- the file lists them by their
    // two-letter key, which read as "Germany, Egypt, Spain" in English (L16).
    // OSM's convention leads when the install holds it: it is the default (Q803).
    function _ooWorldviewOrder(views, withOsm) {
      const fixed = (views || []).filter(v => v === "iso" || v === "tlc");
      const countries = (views || []).filter(v => v !== "iso" && v !== "tlc")
        .sort((a, b) => ooCountryCompare(_OO_POV_REGION[a] || a, _OO_POV_REGION[b] || b));
      return [...(withOsm ? ["osm"] : []), "contested", ...fixed, ...countries];
    }

    // What a single area's worldview cell means, as a translated sentence. The three
    // cases are genuinely different facts and must not collapse into one another:
    // a country, the area AS ITS OWN STATE, and "no recognised state" -- which is a
    // viewpoint's explicit refusal to assign, not a missing value.
    function _ooDisputedViewNote(area, view) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      if (view === "contested") return t("no claimant assigned in this view");
      const v = (area.views || {})[view];
      if (v === "self") return t("recognised as its own state in this view");
      if (!v) return t("assigned to no recognised state in this view");
      return t("attributed to") + " " + ooRegionName(v);
    }

    // An area's name in the reader's locale, from Natural Earth's own NAME_<lang>
    // field -- DATA the source supplies, never a translation this app invented. Falls
    // back to the English name when the source carries no field for that locale.
    // THE LOCALE COMES FROM `current()`, the one reader i18n.js exports (as ooRegionName
    // does). This read `OOI18N.lang`, which i18n.js never defined, so every area kept its
    // English name in fr/ar/zh while the claimants beside it translated (row R, R1).
    function _ooDisputedName(area) {
      const lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      return (area.names && area.names[lang]) || area.name || "";
    }

    // Every claim on an area, as a list the reader can see at once. A claim with no
    // ISO code is the area's OWN claim to statehood (Abkhazia, Somaliland, Northern
    // Cyprus) -- it has no alpha-2 to look up, so its name travels with it, and
    // dropping it would list only the parent state, which is the silent pick itself.
    function _ooDisputedClaims(area) {
      return (area.claims || []).map(c => c.a2 ? ooRegionName(c.a2, c.name) : c.name).join(" / ");
    }

    // The CONTESTED layer. Drawn ABOVE the choropleth so a contested area is never
    // hidden by a country fill, and always carrying the hatch + dashed edge, in EVERY
    // worldview -- switching view changes the attribution, never whether the dispute
    // is shown.
    function _ooDisputedLayer(disputed, view, fillFor, values) {
      if (!disputed || !Array.isArray(disputed.areas)) return { markup: "", shown: 0 };
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      let shown = 0;
      const markup = disputed.areas.map(a => {
        const d = _ooMapPath(a.rings);
        if (!d) return "";
        shown++;
        // Under a named worldview the area takes that view's country fill, so the
        // difference between conventions is visible rather than merely stated. Under
        // the default it takes none.
        const who = view === "contested" ? null : (a.views || {})[view];
        const v = (who && who !== "self") ? (values || {})[who] : undefined;
        const under = (typeof v === "number" && isFinite(v))
          ? `<path d="${d}" fill="${fillFor(v)}" stroke="none"/>` : "";
        const claims = _ooDisputedClaims(a);
        const ti = `${_ooDisputedName(a)} — ${ooLabelText(t("contested"), claims)} · ${_ooDisputedViewNote(a, view)}`;
        // The CLICK follows the visible attribution and nothing else. Under a named
        // worldview the area drills into the country that view attributes it to, which
        // is what the reader is looking at. Under the default it carries no `data-iso`
        // at all, so a click does NOT quietly drill into one claimant -- that silent
        // pick is the thing Q826 forbids, and it would be invisible in a screenshot.
        const drill = (who && who !== "self") ? ` data-iso="${esc(who)}" style="cursor:pointer"` : "";
        // The claims ride a TITLE ATTRIBUTE, not an SVG <title> child (row R, R9): the
        // #oo-tip convention (#17) marks [title] elements and opens its bubble on hover,
        // focus AND long-press, while a <title> child only ever reached a mouse. One
        // carrier, so a desktop hover shows one bubble, never the native one beside it.
        return under + `<path d="${d}" fill="url(#oomap-contested)" stroke="var(--caveat)" `
          + `stroke-width="0.6" stroke-dasharray="2.4 1.6" vector-effect="non-scaling-stroke" `
          + `data-oomap-disputed="${esc(a.id)}"${drill} title="${esc(ti)}"></path>`;
      }).join("");
      return { markup, shown };
    }

    // The contested layer UNDER OSM'S CONVENTION: OSM's own disputed and claimed areas,
    // hatched like every contested area, each with every party its tags name. The
    // attribution is `held_by` -- the countries whose border, as OSM draws it, contains
    // the area. Exactly one: the area takes that country's fill and click, as under a
    // named worldview. None or several: attributed to no one, and the hover says which,
    // because choosing between two borders that both contain it would be the silent pick.
    function _ooOsmContestedLayer(conv, fillFor, values) {
      if (!conv) return { markup: "", shown: 0 };
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      let shown = 0;
      const markup = conv.areas.map(a => {
        const d = _ooMapPath(a.rings);
        if (!d) return "";
        shown++;
        const held = (a.held_by || []).map(h => String(h.a2 || "").toLowerCase()).filter(Boolean);
        const who = held.length === 1 ? held[0] : null;
        const v = who ? (values || {})[who] : undefined;
        const under = (typeof v === "number" && isFinite(v)) ? `<path d="${d}" fill="${fillFor(v)}" stroke="none"/>` : "";
        const claims = (a.claims || []).map(c => c.a2 ? ooRegionName(String(c.a2).toLowerCase()) : c.code).join(" / ");
        const note = who ? t("attributed to") + " " + ooRegionName(who)
          : held.length ? ooLabelText(t("inside several countries' borders in OpenStreetMap, attributed to none"), held.map(h => ooRegionName(h)).join(" / "))
          : t("inside no country's border in OpenStreetMap, attributed to none");
        const partial = a.complete === false ? " · " + t("OpenStreetMap names only one party") : "";
        const nm = _ooDisputedName(a) || a.id;
        const ti = `${nm} — ${ooLabelText(t("contested"), claims || t("no party named"))}${partial} · ${note}`;
        const drill = who ? ` data-iso="${esc(who)}" style="cursor:pointer"` : "";
        return under + `<path d="${d}" fill="url(#oomap-contested)" stroke="var(--caveat)" `
          + `stroke-width="0.6" stroke-dasharray="2.4 1.6" vector-effect="non-scaling-stroke" `
          + `data-oomap-disputed="${esc(a.id)}" data-oomap-convention="osm"${drill} title="${esc(ti)}"></path>`;
      }).join("");
      return { markup, shown };
    }

    // `dec` is the decimals of a map unit kept per coordinate. The world view keeps one (0.1
    // unit is ~5 km), which is all a 1,100 px world can show and keeps the path strings
    // short; a zoomed view needs more or the vertices of a 0.1 km border collapse onto the
    // same grid point however many are drawn (_ooLodDecimals).
    function _ooMapPath(rings, dec) {                 // [[lon,lat]...] rings -> SVG path 'd'
      const dp = dec || 1;
      return (rings || []).map(ring => ring.length
        ? "M" + ring.map(p => { const q = project(p[0], p[1]); return `${q.x.toFixed(dp)} ${q.y.toFixed(dp)}`; }).join("L") + "Z" : "").join(" ");
    }
    // Sequential fill: t in [0,1] -> theme accent over panel2. The MINIMUM data
    // value still reads as >=12% accent so a data area is never mistaken for the
    // hatched "no data" fill. color-mix inherits the active theme palette.
    function _ooMapFill(t) {
      const pct = Math.round(12 + Math.max(0, Math.min(1, t)) * 88);
      return `color-mix(in srgb, var(--accent) ${pct}%, var(--panel2))`;
    }
    // Diverging fill for SIGNED data (e.g. mean tone): t in [-1,1] -> a
    // theme-aware red(--err)..panel..green(--ok) ramp (negative left, positive
    // right). Signed data must never ride a one-sided sequential scale.
    function _ooMapFillDiverging(t) {
      const m = Math.max(-1, Math.min(1, t));
      const pct = Math.round(10 + Math.abs(m) * 80);
      return `color-mix(in srgb, ${m < 0 ? "var(--err)" : "var(--ok)"} ${pct}%, var(--panel2))`;
    }

    // Signal marker SHAPE by certainty class (THEME-2): colour = kind, shape =
    // certainty, so the map reads without relying on colour alone.
    function _ooSigClass(s) {
      if (s && s.source === "corpus-mention") return "deduced";   // extracted from text, never confirmed
      if (s && !s.confirmed) return "scheduled";                  // an upcoming/unconfirmed event
      return "confirmed";
    }
    function _ooSigClassLabel(cls) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      return cls === "deduced" ? t("deduced · never confirmed")
        : cls === "scheduled" ? t("scheduled / unconfirmed") : t("confirmed");
    }
    // Returns the SVG marker element string: confirmed = circle, scheduled =
    // triangle, deduced = diamond. `fill` is the pre-built fill/stroke attr string.
    // THE SIGNALS LAYER, ALONE (2026-09-09). Extracted from ooMap verbatim so the focus
    // slider can redraw it WITHOUT rebuilding the map underneath it: `focusT` feeds
    // nothing else -- not the choropleth, not the grid, not the labels or the OSM overlay
    // -- yet a drag frame re-projected and re-serialised all 229 countries (540 rings,
    // 71,184 coordinate pairs) into fresh path `d` strings, replaced the whole host's
    // innerHTML and re-attached every listener, in order to move a handful of circles.
    //
    // PURE, and it can be: `project()` is a module-level pure function and zoom rides the
    // SVG viewBox, so the projection does not depend on the current view. That is what
    // makes the cheap path safe rather than a cache that can go stale. THE PRECONDITION
    // SURVIVED THE EQUAL EARTH MIGRATION (Q801, 2026-09-16) and is pinned by
    // tests/oomap_focus_redraw_node_test.js: if `project` ever learns about the viewBox,
    // this fast path starts MISPLACING markers rather than merely showing stale ones,
    // and that reads as a data bug rather than a rendering one.
    function _ooSignalLayer(opts) {
      if (!opts.signalsOn || !Array.isArray(opts.signals)) {
        return { markup: "", kinds: [], visible: [] };
      }
      const focus = opts.focusT, win = opts.windowY || 0;
      const visible = opts.signals.filter(s => s.lat != null && s.lon != null
        && typeof s.t === "number"
        && (!win || focus == null || Math.abs(s.t - focus) <= win));
      const kinds = [...new Set(visible.map(s => s.kind))];
      const markup = visible.map((s, i) => {
          const _sp = project(s.lon, s.lat), x = +_sp.x.toFixed(1), y = +_sp.y.toFixed(1);
          const dist = focus == null ? 0 : Math.abs(s.t - focus);
          const op = Math.max(0.2, 1 - (win ? dist / win : 0) * 0.8);
          // Item 2 (field-feedback A6, ruled): a hazard's radius scales with its
          // REAL magnitude (sqrt scale -- area, not radius, grows linearly with
          // magnitude, so a M9 doesn't visually swallow a M5) when one is known;
          // a GDACS non-quake alert (no magnitude) falls through to the SAME
          // honest default every other kind already uses -- never a fabricated
          // size for a fact the provider didn't state.
          const r = (s.kind === "hazard" && typeof s.magnitude === "number")
            ? Math.min(9, 2.4 + Math.sqrt(Math.max(0, s.magnitude)) * 1.2)
            : (s.confirmed ? 3 : 2.4);
          const col = kindColor(s.kind);
          // SHAPE encodes the event's CERTAINTY CLASS (field test 2026-06-19,
          // THEME-2: "deduced events as shapes"), COLOUR encodes the kind — so the
          // map reads without relying on colour alone: a corpus-extracted (deduced,
          // never-confirmed) event is a hollow DIAMOND, a scheduled/unconfirmed
          // future event a hollow TRIANGLE, a confirmed event a filled CIRCLE. The
          // shape is FIXED per event (independent of the focus slider) so sliding
          // the time window never morphs a marker.
          const cls = _ooSigClass(s);
          const ring = cls === "confirmed"
            ? `fill="${col}" fill-opacity="0.82" stroke="var(--bg)" stroke-width="0.4"`
            : `fill="transparent" stroke="${col}" stroke-width="1.1"${cls === "deduced" ? ' stroke-dasharray="1.6 1.2"' : ""}`;
          const ti = `${s.title} — ${fmtDate(s)} · ${kindLabel(s.kind)}${s.place ? " · " + s.place : ""} · ${_ooSigClassLabel(cls)}`;
          // a larger transparent hit disc keeps the whole marker clickable (the
          // temporal-map lesson: hollow rings were clickable only on the 1px edge).
          const clk = opts.onSignal ? ` data-oomap-sig="${i}" style="cursor:pointer"` : "";
          return `<g${clk} opacity="${op.toFixed(2)}">`
            + (opts.onSignal ? `<circle cx="${x}" cy="${y}" r="${(r + 3.5).toFixed(1)}" fill="transparent" title="${esc(ti)}"></circle>` : "")
            + _ooSigMarker(cls, x, y, r, ring, esc(ti)) + `</g>`;
      }).join("");
      return { markup, kinds, visible };
    }

    // ------------------------------------------------------------------ //
    // Q819 STEP 1: the wiki lane's located pages, drawn through THE seam.
    //
    // "Through the seam" is the whole point of the ruling's ordering. This layer does
    // not own a projection, a graticule or an aspect ratio -- it calls project(lon,
    // lat) like every other surface, so a page and a country border can never end up
    // drawn on two different worlds. That is also what makes step 2 (0.5) a join
    // rather than a second map: an OSM object tagged with the same QID lands on the
    // same coordinate because it goes through the same function.
    //
    // A POINT IS A POINT, NOT A MAGNITUDE. Every marker is the same size: the lane
    // knows a page HAS a coordinate and nothing else about it, and sizing by edit
    // count or by anything else would encode a quantity onto a channel the operator
    // would read as importance. The one visual distinction is the QID -- filled means
    // joinable in 0.5, hollow means not -- and it is stated in the legend rather than
    // left as a pattern to notice.
    //
    // NOTHING IS THINNED. The detailed-curves rule ("no arbitrary downsampling
    // anywhere") is about points on a map as much as about a series on a chart; the
    // endpoint bounds its answer and SAYS so, and this draws what it was given.
    let _wikiLayerCache = null;

    async function ooWikiPlaces(force) {
      if (_wikiLayerCache !== null && !force) return _wikiLayerCache;
      try {
        const d = await api("/api/wiki/lane/places");
        _wikiLayerCache = (d && d.measured === true) ? d : false;
        // R17 step 4 (R678): infobox addresses located in the local OpenStreetMap index ride the same layer, each with its provenance.
        // Their own read, so a failure here leaves the page points drawn and simply adds no squares.
        if (_wikiLayerCache) {
          try {
            const a = await api("/api/wiki/lane/located-addresses?limit=20000");
            if (a && a.measured === true && Array.isArray(a.points)) {
              _wikiLayerCache.addresses = a.points;
              // Partial is said, never drawn as the whole: the scan is incremental and the answer bounded.
              _wikiLayerCache.addressesPartial = a.complete !== true || a.truncated === true || a.from_previous_read === true;
              _wikiLayerCache.addressesRead = a.texts_read || {};
              _wikiLayerCache.addressesHeld = a.texts_held || {};
            }
          } catch (_e2) { /* no squares: the scope sentence in the legend still says what is never located */ }
        }
      } catch (_e) {
        // FALSE means "asked and could not read", which the caller renders as an
        // honest absence. NULL would mean "not asked yet" and would make it ask again
        // on every redraw.
        _wikiLayerCache = false;
      }
      return _wikiLayerCache;
    }

    function _ooWikiLayer(payload) {
      if (!payload || payload.measured !== true || !Array.isArray(payload.points)) {
        return { markup: "", n: 0 };
      }
      const markup = payload.points.map((pt) => {
        if (typeof pt.lat !== "number" || typeof pt.lon !== "number") return "";
        const sp = project(pt.lon, pt.lat);
        const x = (+sp.x).toFixed(1), y = (+sp.y).toFixed(1);
        const joinable = pt.joinable === true;
        const paint = joinable
          ? 'fill="var(--accent)" fill-opacity="0.8" stroke="var(--bg)" stroke-width="0.4"'
          : 'fill="transparent" stroke="var(--accent)" stroke-width="1"';
        const label = (pt.title || pt.external_id || "") + (pt.edition ? " (" + pt.edition + ")" : "");
        return `<circle cx="${x}" cy="${y}" r="2.4" ${paint} title="${esc(label)}"></circle>`;
      }).join("") + (Array.isArray(payload.addresses) ? payload.addresses.map(_ooWikiAddrMarker).join("") : "");
      return { markup, n: payload.points.length + (Array.isArray(payload.addresses) ? payload.addresses.length : 0) };
    }

    // A located infobox address: a small square (an address, not a page's own coordinate), its provenance in the hover -- the page and
    // edition, the infobox field and the address as written, the OpenStreetMap object and its extract date.
    function _ooWikiAddrMarker(pt) {
      if (!pt || typeof pt.lat !== "number" || typeof pt.lon !== "number") return "";
      const sp = project(pt.lon, pt.lat);
      const x = (+sp.x - 2).toFixed(1), y = (+sp.y - 2).toFixed(1);
      const tfx = (typeof window !== "undefined" && window.OOI18N && window.OOI18N.tf) ? window.OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const vals = { address: pt.address || "", field: pt.field || "", page: pt.title || pt.external_id || "", edition: pt.edition || "",
        object: pt.osm_object || "", vintage: pt.osm_vintage ? ooIsoDate(pt.osm_vintage) : "" };
      const hover = vals.vintage
        ? tfx("{address}, from the {field} field of {page} ({edition}). Located at OpenStreetMap {object}, extract of {vintage}.", vals)
        : tfx("{address}, from the {field} field of {page} ({edition}). Located at OpenStreetMap {object}; the extract states no date.", vals);
      // Row 291 (R775): once a daily change file was applied, the last one's own date (or that it was not read) follows, in the words
      // every OSM surface uses (app-core.js), from the one country_data_date. Nothing is added while none was applied.
      const upd = (typeof ooOsmUpdatesClause === "function") ? ooOsmUpdatesClause(pt.osm_data_date) : "";
      const title = upd ? `${hover} · ${upd}` : hover;
      return `<rect x="${x}" y="${y}" width="4" height="4" fill="var(--accent)" stroke="var(--bg)" stroke-width="0.4" title="${esc(title)}"></rect>`;
    }

    // The kind chips of the legend, as their own fragment: the visible KINDS change as
    // the focus window slides (a window with no floods should not keep claiming a flood
    // chip), so the cheap path has to refresh them too. Same markup either way -- one
    // renderer, so the two paths cannot drift into drawing the legend differently.
    function _ooSigKindsHtml(kinds) {
      return (kinds || []).map(k => `<span style="display:inline-flex;align-items:center;gap:4px">`
        + `<span style="width:9px;height:9px;border-radius:50%;background:${kindColor(k)}"></span>`
        + `${esc(kindLabel(k))}</span>`).join("");
    }

    // THE CHEAP PATH for a focus-slider drag. Redraws ONLY what the focus moment feeds:
    // the signal markers, the kind chips, the year label, and the click-resolution list.
    // Returns false when it cannot be sure it is safe -- no rendered map, no signals
    // layer in the DOM, no stashed opts -- and the caller falls back to the full render.
    // Refusing beats guessing here: a half-updated map is worse than a slow one.
    function _ooMapFocusRedraw(host, opts) {
      if (!host) return false;
      const layer = host.querySelector("[data-oomap-siglayer]");
      if (!layer) return false;                      // signals off, or never rendered
      const sig = _ooSignalLayer(opts);
      layer.innerHTML = sig.markup;
      const chips = host.querySelector("[data-oomap-sigkinds]");
      if (chips) chips.innerHTML = _ooSigKindsHtml(sig.kinds);
      const lbl = host.querySelector("[data-oomap-focuslabel]");
      if (lbl) lbl.textContent = opts.focusLabel || "";
      host._ooSigVisible = sig.visible;              // click-to-detail resolves against THIS list
      // The markers were replaced, so their listeners went with them. Re-attached here
      // and nowhere else -- the rest of the map's wiring is untouched, which is the
      // whole point.
      if (opts.onSignal) {
        host.querySelectorAll("[data-oomap-sig]").forEach(g =>
          g.addEventListener("click", () => {
            const s2 = (host._ooSigVisible || [])[+g.dataset.oomapSig];
            if (s2) opts.onSignal(s2, host._ooSigVisible || []);
          }));
      }
      return true;
    }

    function _ooSigMarker(cls, x, y, r, fill, titleEsc) {
      // The hover rides a title ATTRIBUTE (row 268, invariant #17): #oo-tip opens it on hover and touch long-press, where
      // an SVG <title> child only ever reached a mouse. (An SVG marker takes no keyboard focus.)
      const ttl = ` title="${titleEsc}"`;
      if (cls === "scheduled") {
        const pts = `${x},${(y - r).toFixed(1)} ${(x - r).toFixed(1)},${(y + r * 0.8).toFixed(1)} ${(x + r).toFixed(1)},${(y + r * 0.8).toFixed(1)}`;
        return `<polygon points="${pts}" ${fill}${ttl}></polygon>`;
      }
      if (cls === "deduced") {
        const pts = `${x},${(y - r).toFixed(1)} ${(x + r).toFixed(1)},${y} ${x},${(y + r).toFixed(1)} ${(x - r).toFixed(1)},${y}`;
        return `<polygon points="${pts}" ${fill}${ttl}></polygon>`;
      }
      return `<circle cx="${x}" cy="${y}" r="${r}" ${fill}${ttl}></circle>`;
    }

    // The choropleth scale is LINEAR by default (faithful to magnitude; it
    // surfaces real skew rather than flattening it). opts:
    //   values {iso2:number} · points [{iso2,lat,lon,value,label}] (centroid
    //   fallback) · label · unit · method · caveat · aria · names {iso2:name}
    //   · valueLabel(iso2,v)->string · onCountry(iso2) · labelsOn/onLabels
    async function ooMap(host, opts) {
      if (!host) return;
      opts = opts || {};
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const geo = await _ooMapGeoLoad();
      if (!geo || !geo.countries) { host.innerHTML = `<div class="muted">${esc(t("Map geometry unavailable."))}</div>`; return; }
      // Absent -> no contested layer and no worldview control. The map still draws; it
      // simply makes no claim about disputed areas, which is the honest degrade.
      const disputed = await _ooMapDisputedLoad();
      const osmAdmin = await _ooMapOsmAdminLoad();
      const values = opts.values || {}, names = opts.names || {};
      // Region mode (Q816): the caller measures admin-1 regions, so the scale, the table
      // and the fills are the regions'; countries carry no value of their own here.
      const regionVals = (opts.regionValues && typeof opts.regionValues === "object") ? opts.regionValues : null;
      const nums = Object.values(regionVals || values).filter(v => typeof v === "number" && isFinite(v));
      const maxV = nums.length ? Math.max(...nums) : 0, minV = nums.length ? Math.min(...nums) : 0;
      const span = maxV - minV;
      const diverging = opts.scale === "diverging";
      const maxAbs = nums.length ? Math.max(...nums.map(v => Math.abs(v))) : 0;
      const fillFor = v => diverging
        ? _ooMapFillDiverging(maxAbs > 0 ? v / maxAbs : 0)
        : _ooMapFill(span > 0 ? (v - minV) / span : (v > 0 ? 1 : 0));
      const vlabel = (iso, v) => opts.valueLabel ? opts.valueLabel(iso, v) : `${v} ${opts.unit || ""}`.trim();

      const W = MAP_W, H = MAP_H;
      const grid = _mapGraticule(30, "0.25");

      // Effective geometry: real OSM admin boundaries (opt-in) AUGMENT the coarse
      // 50m polygons by ISO code (#51). An OSM-derived shape REPLACES the bundled
      // one for that country and ADDS countries the 50m set never had (microstates),
      // so a data-bearing microstate renders a true polygon instead of a centroid
      // point. Honest: only closed OSM rings reach here; everything else is unchanged.
      const osmAreas = opts.osmAreas || null;
      let eff = geo.countries, osmUsed = 0, osmCountries = 0;
      // The SHIPPED OSM countries (0.5 row E) replace Natural Earth's polygon country by
      // country, keyed by the alpha-2 the artifact carries beside its alpha-3 key. The
      // user's own downloaded regions (#51, below) still win over both.
      const admin0 = osmAdmin && osmAdmin.admin0 && osmAdmin.admin0.countries ? osmAdmin.admin0 : null;
      if (admin0) {
        eff = Object.assign({}, geo.countries);
        for (const a3 in admin0.countries) {
          const c = admin0.countries[a3], a2 = (c && c.a2 || "").toLowerCase();
          if (!a2 || !c.rings || !c.rings.length) continue;
          eff[a2] = { name: (geo.countries[a2] && geo.countries[a2].name) || c.name || a3, rings: c.rings, osmAdmin: true, a3, nFull: c.full_vertices, fullBoxes: c.full_boxes };
          osmCountries++;
        }
      }
      if (osmAreas) {
        eff = Object.assign({}, eff);
        for (const iso in osmAreas) {
          const a = osmAreas[iso];
          if (!a || !a.rings || !a.rings.length) continue;
          eff[iso] = { name: (geo.countries[iso] && geo.countries[iso].name) || a.name || iso, rings: a.rings, osm: true };
          osmUsed++;
        }
      }
      const geoCodes = new Set(Object.keys(eff).map(s => s.toLowerCase()));
      // The OSM countries are drawn at the stride the budget allows for the world view (the
      // Natural Earth ones are small and drawn whole); zooming redraws them (_ooLodAttach).
      const a0Step = _ooLodStep(Object.values(eff).filter(c => c.osmAdmin).map(c => _ooRingsVertices(c.rings)), OOMAP_ADMIN1_VERTEX_CAP);
      let paths = "";
      for (const [iso, c] of Object.entries(eff)) {
        const code = iso.toLowerCase(), v = regionVals ? undefined : values[code];
        const has = typeof v === "number" && isFinite(v);
        const d = _ooMapPath(c.osmAdmin ? _ooStrideRings(c.rings, a0Step) : c.rings); if (!d) continue;
        const fill = has ? fillFor(v) : "url(#oomap-nodata)";
        const title = `${ooRegionName(code, c.name)} — ${has ? vlabel(code, v) : t("no data")}${c.osm ? " · " + t("boundary from OSM") : ""}`;
        paths += `<path d="${d}" fill="${fill}" fill-rule="evenodd" stroke="${c.osm ? "var(--accent)" : "var(--border)"}" stroke-width="${c.osm ? "0.5" : "0.3"}" data-iso="${esc(code)}"`
          + `${opts.onCountry ? ' style="cursor:pointer"' : ""} title="${esc(title)}"></path>`;
      }
      // Centroid POINT fallback: areas WITH data but NO polygon (microstates).
      const pointRows = (opts.points || []).filter(p => p.lat != null && p.lon != null
        && typeof p.value === "number" && isFinite(p.value) && !geoCodes.has((p.iso2 || "").toLowerCase()));
      let pts = "";
      for (const p of pointRows) {
        const _pp = project(p.lon, p.lat), x = _pp.x.toFixed(1), y = _pp.y.toFixed(1), iso = (p.iso2 || "").toLowerCase();
        pts += `<circle cx="${x}" cy="${y}" r="2.4" fill="${fillFor(p.value)}" stroke="var(--accent)" stroke-width="0.5" `
          + `data-iso="${esc(iso)}"${opts.onCountry ? ' style="cursor:pointer"' : ""}`
          + ` title="${esc((p.label || p.iso2 || "") + " — " + vlabel(iso, p.value) + " " + t("(shown as a point)"))}"></circle>`;
      }
      // Mentioned-places OVERLAY (switchable, slice 4): hollow markers DISTINCT
      // from the solid centroid points, sized by article spread (raw count). A
      // different data layer (what the corpus mentions, deduced) over the fills.
      let overlayPts = "";
      if (opts.placesOn && Array.isArray(opts.overlayPoints)) {
        const ov = opts.overlayPoints.filter(p => p.lat != null && p.lon != null);
        const ovMax = Math.max(1, ...ov.map(p => +p.value || 0));
        for (const p of ov) {
          const _op = project(p.lon, p.lat), x = _op.x.toFixed(1), y = _op.y.toFixed(1);
          const r = (1.3 + 3.2 * Math.sqrt((+p.value || 0) / ovMax)).toFixed(1);
          overlayPts += `<circle cx="${x}" cy="${y}" r="${r}" fill="none" stroke="var(--accent)" stroke-width="0.7" opacity="0.85"`
            + ` title="${esc((p.label || "") + " — " + (p.value != null ? fmtNum(p.value) + " " + t("articles") + " " : "") + t("(mentioned, deduced)"))}"></circle>`;
        }
      }

      // Server-IP location LAYER (data-arch slice 6c): the captured server IPs,
      // geolocated OFFLINE, as filled VIOLET squares — DISTINCT from the editorial
      // source-country choropleth and from the hollow mentioned-places circles. It is
      // OUR network vantage point (CDN edge / anycast), never the publisher's origin.
      let serverPts = "";
      if (opts.serverOn && Array.isArray(opts.serverPoints)) {
        const sv = opts.serverPoints.filter(p => p.lat != null && p.lon != null);
        const svMax = Math.max(1, ...sv.map(p => +p.value || 0));
        for (const p of sv) {
          const _vp = project(p.lon, p.lat), cx = _vp.x, cy = _vp.y;
          const s = 2 + 3 * Math.sqrt((+p.value || 0) / svMax);
          serverPts += `<rect x="${(cx - s / 2).toFixed(1)}" y="${(cy - s / 2).toFixed(1)}" width="${s.toFixed(1)}" height="${s.toFixed(1)}" fill="#8b5cf6" stroke="var(--panel)" stroke-width="0.4" opacity="0.85"`
            + ` title="${esc((p.label || "") + " — " + (p.value != null ? fmtNum(p.value) + " " + t("articles") + " " : "") + t("(server IP location)"))}"></rect>`;
        }
      }

      // Signals LAYER (slice 5a — folding the temporal map in): curated/extracted
      // EVENTS placed in space AND time, kind-coloured, filtered by the focus
      // window and faded by distance in time. Reuses the temporal map's data
      // (/api/timemap) + helpers (kindColor / TMAP_KINDS / fmtYear / fmtDate). The
      // in-map slider moves the focus moment. Confirmed = filled, future/unconfirmed
      // = a hollow/dashed ring (the temporal map's honest convention).
      // ABOVE the choropleth: a contested area must never be hidden by a country fill.
      const osmConv = _ooOsmConvention(osmAdmin && osmAdmin.admin0);
      const wv = _ooEffectiveWorldview(_ooMapWorldview, osmConv);
      const _disp = wv === OOMAP_WORLDVIEW_OSM
        ? _ooOsmContestedLayer(osmConv, fillFor, values)
        : _ooDisputedLayer(disputed, wv, fillFor, values);
      // The picker appears whenever there is more than one convention to compare.
      const wvViews = _ooWorldviewOrder(disputed ? disputed.views : [], !!osmConv);
      const tfb2 = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      // The admin-1 outlines sit between the fills and the contested hatch. Each hover
      // repeats its country's line, so pointing at a region never hides the country value.
      const _adm1 = _ooAdmin1Layer(osmAdmin && osmAdmin.admin1, (cc) => {
        const v = values[cc], has = typeof v === "number" && isFinite(v);
        return `${ooRegionName(cc, (eff[cc] && eff[cc].name) || cc)} — ${has ? vlabel(cc, v) : t("no data")}`;
      }, regionVals, fillFor, vlabel);
      // The table's rows: the caller's own (a continent view), else every region or
      // country with a value. The "no data" names are every drawn area without one.
      const admin1Regs = (osmAdmin && osmAdmin.admin1 && osmAdmin.admin1.regions) || {};
      let rankRows, rankGap = [];
      const isNum = v => typeof v === "number" && isFinite(v);
      if (Array.isArray(opts.tableRows)) {
        rankRows = opts.tableRows.filter(r => isNum(r.value));
      } else if (regionVals) {
        rankRows = Object.keys(regionVals).filter(k => isNum(regionVals[k])).map(k => {
          const r = admin1Regs[k];
          const cc = r && (r.a2 || "").toLowerCase();
          const label = r ? `${_ooAdmin1Name(r)} (${r.key === "iso3166-2" ? k : ooLabelText(t("OSM relation"), String(r.osm))})${cc ? " · " + ooRegionName(cc, cc) : ""}` : k;
          return { label, value: regionVals[k], text: vlabel(k, regionVals[k]) };
        });
        rankGap = Object.keys(admin1Regs).filter(k => !isNum(regionVals[k])).map(k => _ooAdmin1Name(admin1Regs[k]) || k);
      } else {
        rankRows = Object.keys(values).filter(k => isNum(values[k])).map(k => {
          const cc = ooCountryCode(k), nm = ooRegionName(k, names[k] || (eff[k] && eff[k].name) || k);
          return { label: nm && cc && nm !== cc ? `${nm} (${cc})` : (nm || cc || k), value: values[k], text: vlabel(k, values[k]) };
        });
        rankGap = Object.keys(eff).filter(k => !isNum(values[k.toLowerCase()])).map(k => ooRegionName(k.toLowerCase(), eff[k].name || k));
      }
      const rankHtml = _ooRankedTable(rankRows, rankGap, opts);
      const neKept = Object.values(eff).filter(c => !c.osmAdmin && !c.osm).length;
      const _bsrc = _ooBoundarySource(admin0, osmAdmin && osmAdmin.admin1, osmCountries, _adm1.shown, false /* the view-following redraw owns the "drawn thinner" sentence (_ooLodAttach) */, neKept,
        { n: osmUsed, date: opts.osmGeo && opts.osmGeo.extractDate });
      const hasAdmin1 = !!(osmAdmin && osmAdmin.admin1 && osmAdmin.admin1.regions);

      const _sig = _ooSignalLayer(opts);
      const signalPts = opts.signalsOn ? `<g data-oomap-siglayer>${_sig.markup}</g>` : "";
      // Q819 step 1's layer. OPT-IN via ``opts.wikiPlaces`` and drawn LAST of the
      // point layers, above the fills and below the labels -- a page's marker sitting
      // under a choropleth patch would be a layer nobody could click. The payload is
      // the caller's: ``ooMap`` fetches nothing of its own, which is what keeps every
      // one of its surfaces free to decide whether this layer belongs on it.
      const _wikiL = _ooWikiLayer(opts.wikiPlaces);
      const wikiPts = _wikiL.markup ? `<g data-oomap-wikilayer>${_wikiL.markup}</g>` : "";
      const sigKinds = _sig.kinds, sigVisible = _sig.visible;

      // sr-only top list + aria summary (chart a11y pattern, PR G).
      const top = Object.keys(values).map(k => [k, values[k]]).filter(r => typeof r[1] === "number")
        .sort((a, b) => b[1] - a[1]).slice(0, 8);
      const srTop = (opts.srRows || top.map(r => (names[r[0]] || r[0].toUpperCase()) + ": " + vlabel(r[0], r[1])))
        .map(s => `<li>${esc(s)}</li>`).join("");
      const aria = opts.aria || opts.label || "map";

      // Dynamic non-overlapping country labels (THEME-2): build candidates from the
      // located areas (opts.points carry lat/lon/label/value), highest-value first.
      // The greedy declutter + the constant-on-screen font size run in
      // _ooMapLayoutLabels on every viewBox change (so labels stay readable as you
      // zoom and never overlap). Opt-in via the in-map "Labels" toggle.
      const labelCands = (opts.labelsOn && Array.isArray(opts.points))
        ? opts.points.filter(p => p.lat != null && p.lon != null && p.label)
            .map(p => ({ ...project(p.lon, p.lat), text: String(p.label), value: +p.value || 0 }))
            .sort((a, b) => b.value - a.value)
        : [];

      // OSM offline-region overlay (THEME-2): the bounded preview parsed by OOPBF
      // from a downloaded .osm.pbf — ways as thin polylines + nodes as faint dots,
      // both CAPPED so a dense region can't choke the SVG. Draws through the same
      // project() seam (no second projection). Honest preview, never fabricated.
      let osmHtml = "";
      const osm = opts.osmOn && opts.osmGeo ? opts.osmGeo : null;
      if (osm) {
        const lines = (osm.lines || []).slice(0, 3000).map(cs => {
          const pts = cs.map(c => { const q = project(c.lon, c.lat); return `${q.x.toFixed(1)},${q.y.toFixed(1)}`; }).join(" ");
          return `<polyline points="${pts}" fill="none" stroke="var(--accent)" stroke-width="0.4" vector-effect="non-scaling-stroke" opacity="0.7"/>`;
        }).join("");
        const allPts = osm.points || [];
        const step = Math.max(1, Math.ceil(allPts.length / 4000));   // sample to cap rendered dots
        let dots = "";
        for (let i = 0; i < allPts.length; i += step) {
          const p = allPts[i];
          const _dp = project(p.lon, p.lat);
          dots += `<circle cx="${_dp.x.toFixed(1)}" cy="${_dp.y.toFixed(1)}" r="0.5" fill="var(--accent)" opacity="0.55"/>`;
        }
        osmHtml = `<g id="oomap-osm">${lines}${dots}</g>`;
      }

      // Granularity + places overlay (slice 4) — finer/coarser spatial resolution,
      // also "controls inside the map". Continent = the per-country values
      // pre-aggregated by the loader; Places = the mentioned-places overlay.
      // THE WORLDVIEW PICKER, inside the map (the "controls inside the map"
      // convention). It changes which convention the contested areas are ATTRIBUTED
      // under; it never changes whether a dispute is drawn. Present whenever the
      // contested layer is, independently of whether this map offers granularity.
      // NO FIXED WIDTH CAP (row R, R7): a 150 px cap cut the default label mid-word, and
      // the part it cut was "(assign nothing)", the one clause that says what the default
      // does. The select sizes to its longest option; at phone width the row wraps.
      const worldviewHtml = (_disp.shown || (osmConv && disputed)) ? `
          <label class="oomap-worldview" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:4px;max-width:100%"
                 title="${esc(t("Disputed areas are always drawn as contested with every claim named. A worldview decides only which claim the area is ATTRIBUTED to here — it is a way to SEE the difference between conventions, never this app's verdict."))}">
            <span class="muted oomap-wv-label" style="font-size:11px">${esc(t("Worldview"))}</span>
            <select class="tiny" data-oomap-worldview aria-label="${esc(t("Worldview"))}" style="font-size:11px;max-width:100%;min-width:0">
              ${wvViews.map(v =>
                `<option value="${esc(v)}"${v === wv ? " selected" : ""}>${esc(_ooWorldviewLabel(v))}</option>`).join("")}
            </select>
          </label>` : "";
      const granHtml = (opts.onGranularity || _disp.shown || hasAdmin1) ? `
        <div class="oomap-gran" role="group" aria-label="${esc(t("Granularity"))}"
             style="display:flex;flex-wrap:wrap;gap:4px;align-items:center;pointer-events:auto">
          ${opts.onGranularity ? `<button class="tiny secondary" data-oomap-gran="country" aria-pressed="${opts.granularity !== "continent"}"${opts.granularity !== "continent" ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(t("Country"))}</button>
          <button class="tiny secondary" data-oomap-gran="continent" aria-pressed="${opts.granularity === "continent"}"${opts.granularity === "continent" ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(t("Continent"))}</button>` : ""}
          ${opts.onPlaces ? `<button class="tiny secondary" data-oomap-places aria-pressed="${opts.placesOn ? "true" : "false"}"${opts.placesOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(t("Places"))}</button>` : ""}
          ${opts.onWiki ? `<button class="tiny secondary" data-oomap-wiki aria-pressed="${opts.wikiOn ? "true" : "false"}"${opts.wikiOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Wikipedia pages your lane follows that carry a coordinate. A page with no coordinate is absent, never placed at 0,0."))}">${esc(t("Wikipedia"))}</button>` : ""}
          ${opts.onSignals ? `<button class="tiny secondary" data-oomap-signals aria-pressed="${opts.signalsOn ? "true" : "false"}"${opts.signalsOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(t("Signals"))}</button>` : ""}
          ${opts.onServer ? `<button class="tiny secondary" data-oomap-server aria-pressed="${opts.serverOn ? "true" : "false"}"${opts.serverOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Server IP locations — offline geo; a CDN edge / anycast host, not the publisher's origin"))}">${esc(t("Server IPs"))}</button>` : ""}
          ${opts.onLabels ? `<button class="tiny secondary" data-oomap-labels aria-pressed="${opts.labelsOn ? "true" : "false"}"${opts.labelsOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(t("Labels"))}</button>` : ""}
          ${opts.onOsm ? `<button class="tiny secondary" data-oomap-osm aria-pressed="${opts.osmOn || opts.osmLane ? "true" : "false"}"${opts.osmOn || opts.osmLane ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Overlay a downloaded offline-map region (preview)"))}">${esc(t("OSM"))}</button>` : ""}
          ${hasAdmin1 && !regionVals ? `<button class="tiny secondary" data-oomap-regions aria-pressed="${_ooMapRegionsOn ? "true" : "false"}"${_ooMapRegionsOn ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Show or hide the first-level regions (states, provinces, regions) OpenStreetMap draws inside each country."))}">${esc(t("Regions"))}</button>` : ""}
          ${worldviewHtml}
        </div>` : "";
      // The layer buttons and the time slider share ONE bottom stack (.oomap-bottom, row 162): the
      // slider used to sit at a fixed 36 px above the edge, so once the buttons wrapped to a second
      // row (more layers, a longer language) it lay over them, and the Signals button that turns it
      // off could not be clicked. Stacked, the slider always sits just above however many rows the
      // buttons take; the empty part of the stack lets clicks and drags through to the map.
      // In-map TIME slider (slice 5a) — appears above the bottom-left controls when
      // the Signals layer is on; sweeps the focus moment (antiquity -> near future).
      // A Linear/Log toggle (batch F item 1) chooses the position->year mapping; the
      // labelled tick strip names the year at 0/¼/½/¾/1 so the scale is never a hidden
      // warp (log ticks bunch at the old end, linear ticks are evenly spaced).
      const _tsc = opts.timeScale === "log" ? "log" : opts.timeScale;   // may be undefined when no toggle
      const scaleBtns = opts.onTimeScale ? `<span class="oomap-tscale" role="group" aria-label="${esc(t("Time scale"))}" style="display:inline-flex;gap:3px">
            <button class="tiny secondary" data-oomap-tscale="linear" aria-pressed="${_tsc !== "log"}"${_tsc !== "log" ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Even year-by-year sweep"))}">${esc(t("Linear"))}</button>
            <button class="tiny secondary" data-oomap-tscale="log" aria-pressed="${_tsc === "log"}"${_tsc === "log" ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""} title="${esc(t("Compress antiquity so recent years — where most events are — get more of the slider"))}">${esc(t("Log"))}</button>
          </span>` : "";
      const tickStrip = (Array.isArray(opts.focusTicks) && opts.focusTicks.length) ? `<div style="position:relative;height:11px;margin-top:1px">
          ${opts.focusTicks.map(tk => {
            const pos = tk.pos <= 0 ? 'left:0;transform:none;text-align:left'
              : tk.pos >= 1 ? 'right:0;left:auto;transform:none;text-align:right'
              : `left:${(tk.pos * 100).toFixed(1)}%;transform:translateX(-50%)`;
            return `<span style="position:absolute;${pos};font-size:8.5px;color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap">${esc(tk.label)}</span>`;
          }).join("")}
        </div>` : "";
      const sliderHtml = opts.signalsOn ? `
        <div class="oomap-time" style="align-self:stretch;display:flex;flex-direction:column;gap:1px;background:color-mix(in srgb, var(--panel) 82%, transparent);padding:3px 8px;border-radius:6px;pointer-events:auto">
          <div style="display:flex;align-items:center;gap:8px">
            <input type="range" data-oomap-focus min="0" max="1000" value="${opts.focusSlider != null ? opts.focusSlider : 1000}" step="1" style="flex:1" aria-label="${esc(t("Moment in focus"))}">
            <strong data-oomap-focuslabel style="font-variant-numeric:tabular-nums;font-size:12px;white-space:nowrap">${esc(opts.focusLabel || "")}</strong>
            ${scaleBtns}
          </div>
          ${tickStrip}
        </div>` : "";

      // In-map dimension picker (the "controls inside the map" convention) — the
      // active dimension paints the choropleth; switching re-colours it.
      const pickerHtml = (opts.dimensions && opts.dimensions.length > 1) ? `
        <div class="oomap-dims" role="group" aria-label="${esc(t("Map dimension"))}"
             style="position:absolute;top:8px;left:8px;display:flex;flex-wrap:wrap;gap:4px;z-index:5;max-width:62%">
          ${opts.dimensions.map(dm => `<button class="tiny secondary" data-oomap-dim="${esc(dm.id)}" aria-pressed="${dm.id === opts.activeDim ? "true" : "false"}"`
            + `${dm.id === opts.activeDim ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>${esc(dm.label)}</button>`).join("")}
        </div>` : "";
      // Legend: a sequential ramp for counts, a diverging red..panel..green ramp
      // for signed data (the 0 sits at the centre stop).
      const legendBar = diverging
        ? `<span class="muted">${esc(fmtNum(minV))}</span>
           <span style="width:110px;height:10px;border:1px solid var(--border);border-radius:3px;background:linear-gradient(to right, ${_ooMapFillDiverging(-1)}, ${_ooMapFillDiverging(0)}, ${_ooMapFillDiverging(1)})"></span>
           <span class="muted">${esc(fmtNum(maxV))}${opts.unit ? " " + esc(opts.unit) : ""}</span>`
        : `<span class="muted">${esc(fmtNum(minV))}</span>
           <span style="width:90px;height:10px;border:1px solid var(--border);border-radius:3px;background:linear-gradient(to right, ${_ooMapFill(0)}, ${_ooMapFill(1)})"></span>
           <span class="muted">${esc(fmtNum(maxV))}${opts.unit ? " " + esc(opts.unit) : ""}</span>`;

      host.innerHTML = `<div class="oomap-wrap" style="position:relative">
        <svg id="oo-choro" viewBox="0 0 ${W} ${H.toFixed(2)}" width="100%" role="img" aria-label="${esc(aria)}"
             style="display:block;border:1px solid var(--border);border-radius:8px;cursor:grab;aspect-ratio:${MAP_ASPECT.toFixed(4)}">
          <defs><pattern id="oomap-nodata" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" fill="var(--panel2)"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--border)" stroke-width="1"/></pattern>
            <!-- CONTESTED: a caveat-coloured cross-hatch, deliberately unlike the
                 no-data hatch (different angle, different colour, transparent ground)
                 so "nobody measured this" and "this border is disputed" can never be
                 mistaken for one another. -->
            <pattern id="oomap-contested" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(-45)">
              <line x1="0" y1="0" x2="0" y2="5" stroke="var(--caveat)" stroke-width="1.1" opacity="0.75"/></pattern></defs>
          ${_mapSphere()}${grid}${paths}${_adm1.markup}${_disp.markup}${pts}${overlayPts}${serverPts}${signalPts}${wikiPts}${osmHtml}
          <g id="oomap-labels"></g>
        </svg>
        <div class="oomap-scale" data-oomap-scale hidden
             title="${esc(t("Measured along the parallel at the centre of the view. This map keeps areas true, not distances, so the scale changes across the map."))}">
          <span class="oomap-scale-bar"></span><span class="oomap-scale-l" dir="ltr"></span></div>
        <button type="button" class="tiny secondary oomap-ctl-toggle" data-oomap-ctl aria-expanded="false"
                title="${esc(t("Show or hide the map's controls"))}">☰ ${esc(t("Map controls"))}</button>
        <div class="oomap-panel">
        <div class="oomap-controls" style="position:absolute;top:8px;right:8px;display:flex;flex-direction:column;gap:4px;z-index:5">
          <button class="tiny secondary" data-oomap="in" title="${esc(t("Zoom in"))}">＋</button>
          <button class="tiny secondary" data-oomap="out" title="${esc(t("Zoom out"))}">－</button>
          <button class="tiny secondary" data-oomap="reset" title="${esc(t("Reset view"))}">⟲</button>
          <button class="tiny secondary" data-oomap="big" title="${esc(t("Enlarge the map"))}">⛶</button>
        </div>
        ${pickerHtml}${(granHtml || sliderHtml) ? `<div class="oomap-bottom" style="position:absolute;bottom:8px;left:8px;right:8px;z-index:5;display:flex;flex-direction:column-reverse;align-items:flex-start;gap:4px;pointer-events:none">${granHtml}${sliderHtml}</div>` : ""}
        </div>
        <ul class="sr-only">${srTop}</ul>
      </div>
      <div class="oomap-legend" style="margin-top:8px;display:flex;flex-wrap:wrap;gap:14px;align-items:center;font-size:12px">
        ${opts.label ? `<span>${esc(opts.label)}</span>` : ""}
        <span style="display:inline-flex;align-items:center;gap:6px">${legendBar}</span>
        <span style="display:inline-flex;align-items:center;gap:5px">
          <span style="width:14px;height:10px;border:1px solid var(--border);background:repeating-linear-gradient(45deg,var(--panel2),var(--panel2) 2px,var(--border) 2px,var(--border) 3px)"></span>
          ${esc(t("no data"))}</span>
        <span class="muted" title="${esc(t("Equal-area: every country is drawn at its true relative size, so the size of a fill is never more evidence than the data gave. Savric, Patterson & Jenny (2018). One projection on every map in this app; there is no projection toggle."))}">${esc(t("Equal Earth · equal-area"))}</span>
        <span class="muted" data-oomap-borders data-i18n-dyn title="${esc(_bsrc.title)}">${esc(_bsrc.label)}</span>
        ${_disp.shown ? `<span style="display:inline-flex;align-items:center;gap:5px"
          title="${wv === OOMAP_WORLDVIEW_OSM
            ? esc(t("Every disputed area is drawn hatched with all of its claims named in the tooltip, in every worldview. OpenStreetMap's convention attributes an area to the country whose border, as OpenStreetMap draws it, contains the area (its on-the-ground rule); an area inside no country's border, or inside several, is attributed to none. Source: OpenStreetMap's boundary=disputed and boundary=claim areas and its country borders, of the date shown, © OpenStreetMap contributors (ODbL 1.0). It is never this app's verdict on who is right; the Worldview control shows the other conventions."))
              + (disputed && Array.isArray(disputed.areas) ? " " + esc(tfb2("Natural Earth's layer lists {n} disputed areas, drawn under the other worldviews.", { n: fmtNum(disputed.areas.length, 0) })) : "")
            : esc(t("Every disputed area is drawn hatched with all of its claims named in the tooltip, in every worldview. A worldview changes only which claim the area is attributed to here, so you can see how the conventions differ — it is never this app's verdict on who is right. Source: Natural Earth's breakaway/disputed layer, which records an assignment per point of view.")) + " " + esc(t("The country outlines underneath come from Natural Earth's own de-facto assignment — a boundary has to be drawn somewhere, and that choice is itself one of the conventions this control lets you compare."))}">
          <span style="width:14px;height:10px;border:1px solid var(--caveat);background:repeating-linear-gradient(-45deg,transparent,transparent 2px,var(--caveat) 2px,var(--caveat) 3px)"></span>
          <span class="card-caveat">${ooLabelHtml(esc(t("Contested")), esc(fmtNum(_disp.shown, 0)))} · ${esc(wv === "contested"
            ? t("every claim shown, none assigned")
            : t("attributed under") + " " + _ooWorldviewLabel(wv))}</span></span>` : ""}
        ${pointRows.length ? `<span class="muted">○ ${esc(t("small areas shown as points"))}</span>` : ""}
        ${opts.placesOn ? `<span class="muted">○ ${esc(t("mentioned places (deduced)"))}</span>` : ""}
        ${opts.wikiPlaces && opts.wikiPlaces.measured ? `<span class="muted">● ${esc(t("Wikipedia page (linked to Wikidata)"))} · ○ ${esc(t("Wikipedia page (not yet linked)"))} · <span title="${esc(t("Addresses outside your OpenStreetMap countries are not located."))}">■ ${esc(t("address from an infobox"))}</span>${opts.wikiPlaces.addressesPartial ? ` <span class="card-caveat">${esc(t("(partial)"))}</span>` : ""}</span>` : ""}
        ${opts.serverOn ? `<span class="muted" style="display:inline-flex;align-items:center;gap:5px"><span style="width:9px;height:9px;background:#8b5cf6"></span>${esc(t("server IP location (CDN edge / anycast)"))}</span>` : ""}
        ${opts.serverOn && opts.serverMeta ? `<span class="muted" title="${esc(t("Many sources sharing one host/ASN — a shape to investigate, never a verdict."))}">${esc(opts.serverMeta)}</span>` : ""}
        ${opts.serverOn ? `<span class="muted">${esc(t("IP Geolocation by DB-IP"))} · <a class="ext-link" href="https://db-ip.com" target="_blank" rel="noopener">db-ip.com</a> · CC BY 4.0</span>` : ""}
        ${opts.signalsOn ? `<span data-oomap-sigkinds>${_ooSigKindsHtml(sigKinds)}</span>` : ""}
        ${opts.signalsOn ? `<span class="muted" style="display:inline-flex;align-items:center;gap:6px" title="${esc(t("Shape = certainty; colour = kind."))}">● ${esc(t("confirmed"))} · ▲ ${esc(t("scheduled"))} · ◆ ${esc(t("deduced"))}</span>` : ""}
        ${opts.osmLane ? `<span class="muted" data-oomap-osmlane data-i18n-dyn>${esc(t("OpenStreetMap: reading the view…"))}</span> <span class="muted">© <a class="ext-link" href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">${esc(t("OpenStreetMap contributors"))}</a> · ODbL 1.0</span>` : ""}
        ${osm ? `<span class="muted" title="${esc(t("Bounded preview from a downloaded .osm.pbf — not the full region; no network."))}">${ooLabelHtml(esc(_ooOsmPreviewDated(osm.extractDate)), esc(_ooOsmCounts(osm)))}</span>` : ""}
      </div>
      ${regionVals && !hasAdmin1 ? `<div class="card-caveat" style="margin-top:4px">${esc(t("This measure is by region, but the region boundaries are not built on this install yet: the table below holds every value."))}</div>` : ""}
      ${rankHtml}
      ${opts.method ? `<div class="hint" style="margin-top:4px">${esc(opts.method)}</div>` : ""}
      ${opts.caveat ? `<div class="card-caveat" style="margin-top:4px">${esc(opts.caveat)}</div>` : ""}`;
      host._ooSigVisible = sigVisible;             // for signal click-to-detail resolution
      host._ooOpts = opts;                         // the cheap focus path reuses these unchanged
      host._ooLabels = labelCands;                 // for the dynamic-label declutter (re-laid-out on zoom)
      host._ooOnLod = () => { if (host.id === "oo-coverage-map") _ooMapSyncOutline(); };
      // The rings the shipped OSM outlines were drawn from, so a zoom can redraw them at the
      // detail the view can use.
      const lodCountries = {};
      for (const [iso, c] of Object.entries(eff)) if (c.osmAdmin) lodCountries[iso.toLowerCase()] = c;
      const lodRegions = osmAdmin && osmAdmin.admin1 && osmAdmin.admin1.regions;
      host._ooLodSrc = (Object.keys(lodCountries).length || (lodRegions && _adm1.shown))
        ? { countries: lodCountries, regions: lodRegions || {},
            detail: (() => {
              const d0 = osmAdmin && osmAdmin.admin0, d1 = osmAdmin && osmAdmin.admin1, v = (d0 || d1 || {}).vintage;
              return { admin0: _ooLodDetailLoader(d0 && d0.split && d0.split.detail, v), admin1: _ooLodDetailLoader(d1 && d1.split && d1.split.detail, v) };
            })(),
            disputed: Object.fromEntries((((wv === OOMAP_WORLDVIEW_OSM ? osmConv : disputed) || {}).areas || []).map(a => [a.id, a])) } : null;
      _wireOoMap(host, opts);
      _ooMapLayoutLabels(host, { x: 0, y: 0, w: W, h: H });   // initial layout (world view)
      _ooMapScaleWatch(host);
      // The caller's own follow-up for a redraw of THIS host (the Regions toggle, the worldview
      // select and another map's worldview change all re-enter here with `host._ooOpts`).
      if (typeof opts.afterRender === "function") opts.afterRender(host);
    }
    // The worldview in force, for a caller outside this file that keys a repaint on it
    // (app-sources.js's coverage stamp): a function, so it hoists across the module order.
    function ooMapWorldview() { return _ooEffectiveWorldview(_ooMapWorldview, _ooOsmConvention(_ooMapOsmAdmin && _ooMapOsmAdmin.admin0)); }
    // Re-render every ooMap host other than `except` that is still in the document and
    // already holds a drawn map, from the options it was last drawn with -- never a fetch
    // (the geometry and the contested asset are cached by then). A host that holds a
    // "Loading…" line or an empty state has no svg and is left for its own loader.
    function _ooMapRedrawOthers(except) {
      document.querySelectorAll("svg#oo-choro").forEach((svg) => {
        const wrap = svg.closest(".oomap-wrap"), host = wrap && wrap.parentElement;
        if (!host || host === except || !host._ooOpts || !host.isConnected) return;
        void ooMap(host, host._ooOpts);
      });
    }
    // THE SCALE BAR (journalist walk 2026-09-30, finding 1c: "zoomed in, I am lost").
    // Equal Earth keeps AREAS true, not distances, so one bar cannot hold for the whole
    // view: it is measured along the parallel through the CENTRE of the view (the great-
    // circle length of a short east-west step there) and the hover says so. The length
    // is rounded DOWN to 1, 2 or 5 x 10^k so the bar never claims more than it spans; a
    // centre outside the globe (the corners of a zoomed-out view) hides the bar rather
    // than guess. Pure arithmetic on the view: no fetch, nothing stored.
    function _ooMapNiceLen(m) {
      if (!(m > 0) || !isFinite(m)) return 0;
      const p = Math.pow(10, Math.floor(Math.log10(m))), f = m / p;
      return (f >= 5 ? 5 : f >= 2 ? 2 : 1) * p;
    }
    function _ooMapKmPerUnit(cx, cy) {
      const a = unproject(cx - 0.5, cy), b = unproject(cx + 0.5, cy);
      if (![a.lon, a.lat, b.lon, b.lat].every(isFinite)) return 0;
      if (Math.abs(a.lon) > 180 || Math.abs(b.lon) > 180 || Math.abs(a.lat) > 90) return 0;
      const R = 6371.0088, r = Math.PI / 180;
      const dLat = (b.lat - a.lat) * r, dLon = (b.lon - a.lon) * r;
      const h = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin(dLon / 2) ** 2;
      return 2 * R * Math.asin(Math.min(1, Math.sqrt(h)));
    }
    function _ooMapScaleBar(host, svg, vb) {
      const box = host && host.querySelector("[data-oomap-scale]"); if (!box || !svg) return;
      if (!vb) { const b = svg.viewBox && svg.viewBox.baseVal; if (!b) return; vb = { x: b.x, y: b.y, w: b.width, h: b.height }; }
      // Screen pixels per map unit from the SVG's own transform, not from its box: the box
      // includes the border and would be wrong the day CSS letterboxes the map.
      const ctm = typeof svg.getScreenCTM === "function" ? svg.getScreenCTM() : null;
      const pxPerUnit = ctm ? Math.hypot(ctm.a, ctm.b) : 0;
      const w = pxPerUnit * vb.w;
      const kmPerUnit = _ooMapKmPerUnit(vb.x + vb.w / 2, vb.y + vb.h / 2);
      if (!(pxPerUnit > 0) || !(kmPerUnit > 0)) { box.hidden = true; return; }
      const kmPerPx = kmPerUnit / pxPerUnit;
      const km = _ooMapNiceLen(Math.min(110, w * 0.3) * kmPerPx);
      const barPx = km / kmPerPx;
      // Too narrow to draw a bar that matches its own label: no bar, never a padded one.
      if (!(km > 0) || barPx < 8) { box.hidden = true; return; }
      const bar = box.querySelector(".oomap-scale-bar"), lab = box.querySelector(".oomap-scale-l");
      if (bar) bar.style.width = `${Math.round(barPx)}px`;
      const fmt = (v) => (typeof fmtNum === "function") ? fmtNum(v, 0) : String(v);
      // "≈": a distance on an equal-area map is approximate, and the mark says so visibly.
      if (lab) lab.textContent = km >= 1 ? `≈ ${fmt(km)} km` : `≈ ${fmt(km * 1000)} m`;
      box.hidden = false;
    }

    // The bar is in SCREEN pixels, so it is re-measured whenever the map's width changes
    // (a window resize, a hidden tab shown, fullscreen), not only on zoom. One observer per
    // host, re-pointed at whichever svg the latest render drew.
    function _ooMapScaleWatch(host) {
      const svg = host && host.querySelector("svg#oo-choro"); if (!svg) return;
      _ooMapScaleBar(host, svg);
      if (typeof ResizeObserver !== "function") return;
      if (host._ooScaleRO) host._ooScaleRO.disconnect();
      host._ooScaleRO = new ResizeObserver(() => _ooMapScaleBar(host, host.querySelector("svg#oo-choro")));
      host._ooScaleRO.observe(svg);
    }

    // Greedy non-overlapping label declutter (THEME-2), re-run on every viewBox
    // change so labels stay constant-size on screen, never overlap, and reveal more
    // detail as you zoom in. Highest-value countries win ties (placed first).
    function _ooMapLayoutLabels(host, vb) {
      const g = host && host.querySelector("#oomap-labels"); if (!g) return;
      const cands = host._ooLabels || [];
      if (!cands.length) { g.innerHTML = ""; return; }
      const fs = Math.max(2.4, 11 * (vb.w / MAP_W));   // ≈ constant on-screen size as the viewBox zooms
      const placed = [], pad = fs * 0.25;
      let out = "";
      for (const c of cands) {
        if (c.x < vb.x || c.x > vb.x + vb.w || c.y < vb.y || c.y > vb.y + vb.h) continue;  // off the visible viewBox
        const w = c.text.length * fs * 0.55 + pad, h = fs * 1.1;
        const box = { x: c.x - w / 2, y: c.y - h / 2, w, h };
        if (placed.some(p => !(box.x + box.w < p.x || box.x > p.x + p.w || box.y + box.h < p.y || box.y > p.y + p.h))) continue;
        placed.push(box);
        out += `<text x="${c.x.toFixed(1)}" y="${c.y.toFixed(1)}" font-size="${fs.toFixed(2)}" text-anchor="middle" `
          + `dominant-baseline="middle" fill="var(--fg)" stroke="var(--panel2)" stroke-width="${(fs * 0.18).toFixed(2)}" `
          + `paint-order="stroke" style="pointer-events:none">${esc(c.text)}</text>`;
        if (placed.length >= 80) break;   // bound the work
      }
      g.innerHTML = out;
    }

    // -- The OSM lane layer (S05-04 S6, Q822 = a) ------------------------------------------ //
    // Canvas 2D over the SVG, fed by /api/osm/view for the box in sight. The SERVER applies the
    // published caps (points per view, vertices per view, the cluster grid) and says which one
    // shaped the answer; this layer draws exactly what came back and states it in the legend,
    // with the caps and the two measured times (read, drawn) in the hover. A view that is still
    // loading keeps the last picture, re-placed; nothing is drawn that the server did not send.
    const OO_OSM_LANE_MIN_ZOOM = 0.00005;
    const _OO_OSM_KIND_STYLE = {
      poi: ["--accent", 0, 1], place: ["--accent", 0, 1], admin: ["--accent", 0, 0.8],
      road: ["--muted", 0, 0.9], power: ["--caveat", 0, 0.9], building: ["--muted", 0.18, 0.6],
      landuse: ["--muted", 0.08, 0.35], water: ["--accent", 0.22, 0.7],
    };
    // THE STREET VIEW (S07-02 S2, Q821 = b): below a view this wide (degrees of longitude, the
    // server's STREET_VIEW_MAX_DEG) the layer asks for the roads alone and draws them itself, by
    // class, from this computer's osm.db: never a tile server, never WebGL. The server applies the
    // caps and leaves out whole classes in its fixed order; this draws exactly what came back.
    const OO_OSM_STREET_MAX_DEG = 0.2;
    // One entry per server class, most important first: [label, stroke px, colour, alpha, casing].
    const _OO_OSM_STREET_STYLE = [
      ["motorways", 4.2, "--accent", 1, true], ["trunk roads", 3.8, "--accent", 0.9, true],
      ["primary roads", 3.4, "--caveat", 0.95, true], ["secondary roads", 2.8, "--caveat", 0.8, true],
      ["tertiary roads", 2.3, "--fg", 0.7, true], ["minor streets", 1.5, "--fg", 0.55, false],
      ["service roads", 1, "--muted", 0.75, false], ["paths", 0.8, "--muted", 0.6, false],
      ["other roads", 0.8, "--muted", 0.5, false],
    ];
    const _OO_OSM_STREET_LABELS = 60;
    // Label widths, measured once per name and font (measureText is the costly call in a dense view).
    const _ooOsmTextW = new Map();
    // toScreen(road) -> the road's vertices in canvas pixels, computed ONCE per road per draw and
    // shared by the strokes and the labels.
    function _ooOsmDrawStreets(ctx, roads, toScreen, color, sz) {
      // One path per class, lowest first, so the important roads sit on top; a casing in the
      // page's background under the major classes keeps them legible where they cross.
      const byK = _OO_OSM_STREET_STYLE.map(() => []);
      const scr = new Map();
      for (const r of roads) {
        if (!r.c || r.c.length < 2) continue;
        const pts = toScreen(r); scr.set(r, pts);
        (byK[r.k] || byK[byK.length - 1]).push(pts);
      }
      ctx.lineCap = "round"; ctx.lineJoin = "round";
      const trace = (lines) => { ctx.beginPath(); for (const l of lines) l.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); };
      for (let k = byK.length - 1; k >= 0; k--) {
        if (!byK[k].length) continue;
        const st = _OO_OSM_STREET_STYLE[k];
        trace(byK[k]);
        if (st[4]) { ctx.globalAlpha = 0.9; ctx.strokeStyle = color("--bg"); ctx.lineWidth = st[1] + 2; ctx.stroke(); }
        ctx.globalAlpha = st[3]; ctx.strokeStyle = color(st[2]); ctx.lineWidth = st[1]; ctx.stroke();
      }
      ctx.globalAlpha = 1;
      // Names: the major and minor named roads, most important first, one label per name, along
      // the longest segment in sight, never overlapping another label, at most _OO_OSM_STREET_LABELS.
      ctx.font = "11px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
      const placed = [], seen = new Set();
      const named = roads.filter((r) => r.name && r.k <= 5 && scr.has(r)).sort((a, b) => a.k - b.k);
      for (const r of named) {
        if (placed.length >= _OO_OSM_STREET_LABELS) break;
        if (seen.has(r.name)) continue;
        const pts = scr.get(r);
        let best = null, bl = 0;
        for (let i = 1; i < pts.length; i++) {
          const [x0, y0] = pts[i - 1], [x1, y1] = pts[i], mx = (x0 + x1) / 2, my = (y0 + y1) / 2;
          if (mx < 0 || my < 0 || mx > sz.w || my > sz.h) continue;
          const len = Math.hypot(x1 - x0, y1 - y0); if (len > bl) { bl = len; best = [x0, y0, x1, y1]; }
        }
        let tw = _ooOsmTextW.get(r.name);
        if (tw == null) { if (_ooOsmTextW.size > 20000) _ooOsmTextW.clear(); tw = ctx.measureText(r.name).width; _ooOsmTextW.set(r.name, tw); }
        if (!best || bl < tw + 8) continue;
        let a = Math.atan2(best[3] - best[1], best[2] - best[0]);
        if (a > Math.PI / 2) a -= Math.PI; else if (a < -Math.PI / 2) a += Math.PI;   // never upside down
        const cx = (best[0] + best[2]) / 2, cy = (best[1] + best[3]) / 2;
        const hw = (Math.abs(Math.cos(a)) * tw + Math.abs(Math.sin(a)) * 12) / 2 + 2;
        const hh = (Math.abs(Math.sin(a)) * tw + Math.abs(Math.cos(a)) * 12) / 2 + 2;
        const box = [cx - hw, cy - hh, cx + hw, cy + hh];
        if (placed.some((p) => !(box[2] < p[0] || box[0] > p[2] || box[3] < p[1] || box[1] > p[3]))) continue;
        placed.push(box); seen.add(r.name);
        ctx.save(); ctx.translate(cx, cy); ctx.rotate(a);
        ctx.lineWidth = 3; ctx.strokeStyle = color("--bg"); ctx.strokeText(r.name, 0, 0);
        ctx.fillStyle = color("--fg"); ctx.fillText(r.name, 0, 0);
        ctx.restore();
      }
      return placed.length;
    }
    function _ooOsmLaneBox(vb) {
      // Equal Earth has no rectangular lon/lat box, so the view's edges are sampled.
      let w = 180, e = -180, s = 90, n = -90;
      for (let i = 0; i <= 8; i++) {
        for (const [px, py] of [[vb.x + vb.w * i / 8, vb.y], [vb.x + vb.w * i / 8, vb.y + vb.h], [vb.x, vb.y + vb.h * i / 8], [vb.x + vb.w, vb.y + vb.h * i / 8]]) {
          const q = unproject(Math.max(0, Math.min(MAP_W, px)), Math.max(0, Math.min(MAP_H, py)));
          if (!isFinite(q.lon) || !isFinite(q.lat)) continue;
          w = Math.min(w, q.lon); e = Math.max(e, q.lon); s = Math.min(s, q.lat); n = Math.max(n, q.lat);
        }
      }
      return { w: Math.max(-180, w), e: Math.min(180, e), s: Math.max(-90, s), n: Math.min(90, n) };
    }
    function _ooOsmLaneLayer(host, svg) {
      const wrap = svg.parentElement; if (!wrap) return null;
      if (getComputedStyle(wrap).position === "static") wrap.style.position = "relative";
      // The canvas sits in a clipping box the size of the map, so a bitmap moved during a gesture
      // (below) never spills over the controls or the page around the map.
      const clip = document.createElement("div");
      clip.setAttribute("aria-hidden", "true");
      clip.style.cssText = "position:absolute;pointer-events:none;overflow:hidden";
      const cv = document.createElement("canvas");
      cv.setAttribute("aria-hidden", "true");
      cv.style.cssText = "position:absolute;left:0;top:0;pointer-events:none;transform-origin:0 0";
      clip.appendChild(cv);
      wrap.appendChild(clip);
      // A re-render of the map (regions toggle, worldview) builds a NEW layer; the old one must
      // stop touching the legend the new one now owns.
      const gen = host._ooLaneGen = (host._ooLaneGen || 0) + 1;
      let data = null, cur = null, timer = null, seq = 0, readMs = null, drawMs = null, raf = 0;
      let drawnAt = null, drawnSz = null, settle = null;
      const css = getComputedStyle(host);
      const color = (v) => (css.getPropertyValue(v) || "").trim() || "#888";
      const place = () => {
        const r = svg.getBoundingClientRect(), pr = wrap.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
        clip.style.left = `${r.left - pr.left}px`; clip.style.top = `${r.top - pr.top}px`;
        clip.style.width = `${r.width}px`; clip.style.height = `${r.height}px`;
        cv.style.width = `${r.width}px`; cv.style.height = `${r.height}px`;
        // Resizing the backing store reallocates it: only when the size really changed.
        const bw = Math.round(r.width * dpr), bh = Math.round(r.height * dpr);
        if (cv.width !== bw) cv.width = bw;
        if (cv.height !== bh) cv.height = bh;
        return { w: r.width, h: r.height, dpr };
      };
      const draw = () => {
        if (host._ooLaneGen !== gen) return;
        const t0 = performance.now();
        const sz = place(), ctx = cv.getContext("2d"); if (!ctx || !cur) return;
        ctx.setTransform(sz.dpr, 0, 0, sz.dpr, 0, 0);
        ctx.clearRect(0, 0, sz.w, sz.h);
        cv.style.transform = ""; cv.style.visibility = ""; drawnAt = { ...cur }; drawnSz = sz;
        if (!data) return;
        const px = (lat, lon) => { const q = project(lon, lat); return [(q.x - cur.x) / cur.w * sz.w, (q.y - cur.y) / cur.h * sz.h]; };
        // Over the caps even for the most important road class, the street answer carries the
        // object layer's own answer, and that is what is drawn.
        const d = data.status === "too-many" && data.fallback ? data.fallback : data;
        if (data.status === "streets") {
          // The projection is view-independent (Q801's seam), so each vertex is projected once per
          // answer and a pan or zoom only rescales it.
          if (!data._proj) data._proj = new Map(data.roads.map((r) => [r, (r.c || []).map(([la, lo]) => { const q = project(lo, la); return [q.x, q.y]; })]));
          const kx = sz.w / cur.w, ky = sz.h / cur.h;
          _ooOsmDrawStreets(ctx, data.roads, (r) => data._proj.get(r).map(([x, y]) => [(x - cur.x) * kx, (y - cur.y) * ky]), color, sz);
        } else if (d.status === "clusters") {
          // Area ∝ count, against the view's largest cluster or 50, whichever is more, so a view
          // of small clusters is not drawn as large as a city's.
          const max = Math.max(50, ...d.clusters.map((c) => c.n));
          ctx.font = "10px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
          for (const c of d.clusters) {
            const [x, y] = px(c.lat, c.lon), r = Math.max(2.5, 18 * Math.sqrt(c.n / max));
            ctx.beginPath(); ctx.arc(x, y, r, 0, 2 * Math.PI);
            ctx.globalAlpha = 0.9; ctx.strokeStyle = color("--bg"); ctx.lineWidth = 3; ctx.stroke();   // a halo over any fill
            ctx.globalAlpha = 0.45; ctx.fillStyle = color("--accent"); ctx.fill();
            ctx.globalAlpha = 1; ctx.strokeStyle = color("--accent"); ctx.lineWidth = 1; ctx.stroke();
            if (r >= 9) { ctx.fillStyle = color("--fg"); ctx.fillText(fmtNum(c.n, 0), x, y); }
          }
        } else if (d.status === "objects") {
          for (const f of d.objects) {
            const st = _OO_OSM_KIND_STYLE[f.k] || ["--muted", 0, 0.8], col = color(st[0]);
            if (f.c && f.c.length >= 2) {
              ctx.beginPath();
              f.c.forEach(([la, lo], i) => { const [x, y] = px(la, lo); if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
              const closed = f.c.length > 3 && f.c[0][0] === f.c[f.c.length - 1][0] && f.c[0][1] === f.c[f.c.length - 1][1];
              if (closed && st[1] > 0) { ctx.globalAlpha = st[1]; ctx.fillStyle = col; ctx.fill(); }
              ctx.globalAlpha = st[2]; ctx.strokeStyle = col; ctx.lineWidth = f.k === "road" ? 1.2 : 0.8; ctx.stroke();
            } else if (f.p) {
              const [x, y] = px(f.p[0], f.p[1]);
              ctx.beginPath(); ctx.arc(x, y, 2.5, 0, 2 * Math.PI);
              ctx.globalAlpha = 0.9; ctx.strokeStyle = color("--bg"); ctx.lineWidth = 2; ctx.stroke();
              ctx.globalAlpha = st[2]; ctx.fillStyle = col; ctx.fill();
            }
          }
        }
        ctx.globalAlpha = 1;
        drawMs = Math.round(performance.now() - t0);
        _ooOsmLaneLegend(host, data, readMs, drawMs);
      };
      const fetchView = async () => {
        if (host._ooLaneGen !== gen) return;
        const my = ++seq, box = _ooOsmLaneBox(cur), t0 = performance.now();
        if (!(box.w < box.e && box.s < box.n)) return;
        try {
          const q = { w: box.w, s: box.s, e: box.e, n: box.n };
          if (box.e - box.w <= OO_OSM_STREET_MAX_DEG) Object.assign(q, { layer: "streets" });
          const d = await api("/api/osm/view?" + new URLSearchParams(q).toString());
          if (my !== seq) return;                        // a newer view was asked for meanwhile
          readMs = Math.round(performance.now() - t0); data = d; draw();
        } catch (e) {
          if (my !== seq || host._ooLaneGen !== gen) return;   // a superseded layer never writes the new one's legend
          const el = host.querySelector("[data-oomap-osmlane]");
          if (el) el.textContent = ((window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x))("OpenStreetMap: the view could not be read.");
        }
      };
      return {
        view(vb) {
          cur = { x: vb.x, y: vb.y, w: vb.w, h: vb.h };
          // DURING A GESTURE the last picture is MOVED, not redrawn: the projection ignores the
          // view (Q801's seam), so a pan or zoom of the drawn bitmap is exactly a translate and a
          // scale, and costs no raster however dense the streets. Measured in Chromium at the
          // caps: redrawing on every wheel or drag event cost 70-115 ms tasks per event; moving
          // the bitmap costs none. The real redraw comes once the view has been still 120 ms,
          // and the read for the new view after 180 ms, as before.
          if (drawnAt && drawnSz && data) {
            const k = drawnAt.w / cur.w;
            const tx = (drawnAt.x - cur.x) / cur.w * drawnSz.w, ty = (drawnAt.y - cur.y) / cur.h * drawnSz.h;
            cv.style.transform = `translate(${tx}px, ${ty}px) scale(${k})`;
            // Far past the drawn scale the moved picture says nothing true (a cluster blown up
            // eightfold): it is hidden until the redraw rather than stretched.
            cv.style.visibility = k > 8 || k < 0.125 ? "hidden" : "";
          } else if (!raf) raf = requestAnimationFrame(() => { raf = 0; draw(); });
          clearTimeout(settle); settle = setTimeout(draw, 120);
          clearTimeout(timer); timer = setTimeout(fetchView, 180);
        },
      };
    }
    // What the lane's data is AS OF, per country in sight: the extract's date and the last daily
    // diff applied, never a claim that it is up to date.
    function _ooOsmLaneVintage(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const day = (iso) => (iso ? ooIsoDate(iso) : t("not stated in the extract"));
      // Row 286 (R775): applied files whose own date was not read say so; "no diff applied" is said only when none was.
      return (d.vintage || []).map((v) => _mapTf("Extract date {a}: {d}.", { a: v.alpha3, d: day(v.extract_date) }) + " "
        + (v.last_diff ? _mapTf("Last applied diff {a}: {d}.", { a: v.alpha3, d: day(v.last_diff) })
          : v.updates === "date_not_read" ? _mapTf("Daily updates applied {a}, data date not read.", { a: v.alpha3 })
          : t("No daily diff applied since the extract."))).join(" ");
    }
    function _ooOsmLaneLegend(host, d, readMs, drawMs) {
      const el = host.querySelector("[data-oomap-osmlane]"); if (!el || !d) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const c = d.caps || {};
      const timing = _mapTf("Read in {read} ms, drawn in {draw} ms on this machine.", { read: fmtNum(readMs, 0), draw: fmtNum(drawMs, 0) });
      if (d.layer === "streets" && d.status !== "no-lane" && d.status !== "not-indexed") {
        // The street view. Its vintage is what the roads are AS OF: the extract's date and the
        // last daily diff applied, per country in sight, never a claim that they are up to date.
        // Row 372(b): drawn live, so a language switch redraws the line from `d` (no request).
        ooLive(el, () => {
          const names = (ks) => {
            const l = ks.map((k) => t((_OO_OSM_STREET_STYLE[(d.classes || []).indexOf(k)] || [k])[0]));
            try { return new Intl.ListFormat((window.OOI18N && OOI18N.current && OOI18N.current()) || "en", { type: "conjunction" }).format(l); }
            catch (e) { return l.join(", "); }
          };
          let sline;
          if (d.status === "no-roads") sline = t("No roads ingested for this area.");
          else if (d.status === "too-many") {
            const fb = d.fallback || {};
            sline = fb.status === "clusters" ? t("Too many roads for one view, even of the most important class: drawn as clusters.")
              : _mapTf("OpenStreetMap, objects in view: {n}. Shapes drawn as points.", { n: fmtNum(fb.total || 0, 0) });
          }
          else {
            sline = _mapTf("OpenStreetMap streets in view: {n}. Drawn: {d}.", { n: fmtNum(d.total, 0), d: fmtNum(d.drawn, 0) });
            if (d.dropped && d.dropped.length) sline += " " + _mapTf("Left out to stay within the caps: {classes}.", { classes: names(d.dropped) });
            // Counted and not drawn, so "Drawn" is what is on the canvas and the rest is accounted for.
            if (d.subpixel) sline += " " + _mapTf("Too small to see at this zoom: {n}.", { n: fmtNum(d.subpixel, 0) });
            if (d.no_shape) sline += " " + _mapTf("With no stored shape: {n}.", { n: fmtNum(d.no_shape, 0) });
          }
          const vint = _ooOsmLaneVintage(d);
          return sline + (vint ? " " + vint : "");
        });
        el.title = `${_mapTf(c.streets_method || "", { points: fmtNum(c.points_per_view, 0), vertices: fmtNum(c.vertices_per_view, 0) })} ${timing}`;
        return;
      }
      ooLive(el, () => {
        let line;
        if (d.status === "no-lane" || d.status === "not-indexed") line = t("OpenStreetMap: no country's map data is ready here yet.");
        else if (d.status === "clusters") line = _mapTf("OpenStreetMap, objects in view: {n}. Drawn as clusters: {c}.", { n: fmtNum(d.total, 0), c: fmtNum(d.clusters.length, 0) });
        else if (d.shapes === "points") line = _mapTf("OpenStreetMap, objects in view: {n}. Shapes drawn as points.", { n: fmtNum(d.total, 0) });
        else line = _mapTf("OpenStreetMap, objects in view: {n}. Drawn one by one.", { n: fmtNum(d.total, 0) });
        // Every layer states its data's date (0.6 gate, row 259), not only the street view.
        const vint = d.status === "no-lane" || d.status === "not-indexed" ? "" : _ooOsmLaneVintage(d);
        return line + (vint ? " " + vint : "");
      });
      el.title = `${_mapTf(c.method || "", { points: fmtNum(c.points_per_view, 0), vertices: fmtNum(c.vertices_per_view, 0), grid: c.cluster_grid })} `
        + (d.status === "clusters" && c.cluster_edge ? `${t(c.cluster_edge)} ` : "")
        + timing;
    }

    // Instance-local viewBox zoom/pan (the Google-Maps "controls inside the map"
    // convention). State lives in a closure per render -- no module globals, so
    // re-renders cannot accumulate listeners (drag listeners are added on
    // mousedown and removed on mouseup).
    function _wireOoMap(host, opts) {
      const svg = host.querySelector("#oo-choro"); if (!svg) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // PF10 = a (2026-09-30): below 600 px the control groups collapse into ONE in-map
      // button that opens them (the CSS does the hiding; above 600 px the button is not
      // shown and nothing here has any visible effect). The panel opens below the map, never
      // over it, so a choice needs no auto-close: closing on a choice hid the focused control
      // (focus fell to <body>, one slider step per opening) and raced the repaint, whose new
      // panel was opened by the state the old panel's listener then reset. Only the button
      // writes the state; a repaint reads it, so the two cannot disagree.
      {
        const wrap = svg.closest(".oomap-wrap");
        const tog = host.querySelector("[data-oomap-ctl]");
        const panel = host.querySelector(".oomap-panel");
        if (wrap && tog && panel) {
          const setOpen = (on) => {
            host._ooCtlOpen = !!on;
            wrap.classList.toggle("oomap-ctl-open", !!on);
            tog.setAttribute("aria-expanded", on ? "true" : "false");
          };
          setOpen(!!host._ooCtlOpen);
          tog.addEventListener("click", () => setOpen(!host._ooCtlOpen));
        }
      }
      const W = MAP_W, H = MAP_H;
      // Reset the ⛶ glyph/title when fullscreen exits (Esc or the button). Wired once.
      // worldmap-fullscreen-hides-legend-caveat (P1): fullscreen used to target
      // .oomap-wrap specifically (the SVG + in-map controls only) -- but
      // .oomap-legend, the method hint, and the caveat div are SIBLINGS of
      // .oomap-wrap, not descendants, so the browser natively hid all three the
      // moment fullscreen engaged (a fullscreen element shows only its own
      // subtree). `host` (the caller's dedicated map container, e.g.
      // #oo-coverage-map) already wraps EVERYTHING this render produces --
      // .oomap-wrap, .oomap-legend, the method hint, and the caveat -- and
      // nothing unrelated, so targeting it instead shows the whole map
      // including its caveat while fullscreen. Verified this does not depend on
      // .oomap-wrap being the exact fullscreen root: the viewBox zoom/pan math
      // operates purely on the SVG's own viewBox attribute (ancestor-
      // independent), and the CSS `.mm-big` fallback class is a generic
      // fixed-position overlay that works on any element.
      if (!host._ooFsWired) {
        host._ooFsWired = true;
        document.addEventListener("fullscreenchange", () => {
          const fsBtn = host.querySelector('[data-oomap="big"]'); if (!fsBtn) return;
          const on = document.fullscreenElement === host;
          fsBtn.textContent = on ? "🗗" : "⛶";
          fsBtn.title = on ? t("Exit fullscreen") : t("Enlarge the map");
        });
      }
      let vb = { x: 0, y: 0, w: W, h: H };
      // The OSM lane layer (S6) is drawn on a canvas over the SVG and follows every view change;
      // with it on, the zoom goes down to street level (a view about 2 km wide).
      const lane = opts && opts.osmLane ? _ooOsmLaneLayer(host, svg) : null;
      const lod = _ooLodAttach(host, svg);
      if (lod) lod.now(vb);        // the legend's hover is right at load, not only after a zoom
      // THE TIGHTEST ZOOM is the lane's for every map: a view about 2 km wide. It was 1,600 km
      // (25x) without the lane, where the 0.1 km detail of a border is a fraction of a pixel and
      // could never be seen. What a deep zoom costs is bounded elsewhere (_ooLodAttach draws
      // only what is in sight, within the vertex budget), so nothing here needs a lower limit.
      const minW = W * OO_OSM_LANE_MIN_ZOOM;
      const apply = () => {
        svg.setAttribute("viewBox", `${vb.x} ${vb.y} ${vb.w} ${vb.h}`);
        _ooMapScaleBar(host, svg, vb);
        // Re-declutter labels for the new viewBox (THEME-2: dynamic, constant-size,
        // non-overlapping — more reveal as you zoom). No-op when labels are off.
        if (host._ooLabels && host._ooLabels.length) _ooMapLayoutLabels(host, vb);
        if (lane) lane.view(vb);
        if (lod) lod.view(vb);
      };
      if (lane) lane.view(vb);
      const zoom = (f, ax, ay) => {
        const cx = ax != null ? ax : vb.x + vb.w / 2, cy = ay != null ? ay : vb.y + vb.h / 2;
        const w = Math.min(W, Math.max(minW, vb.w * f)), sc = w / vb.w;
        vb.x = cx - (cx - vb.x) * sc; vb.y = cy - (cy - vb.y) * sc; vb.w = w; vb.h *= sc; apply();
      };
      host.querySelectorAll("[data-oomap]").forEach(b => b.addEventListener("click", () => {
        const a = b.dataset.oomap;
        if (a === "in") zoom(0.7); else if (a === "out") zoom(1.4);
        else if (a === "big") {
          // TRUE fullscreen (field test 2026-06-19 #12), with a CSS fallback for
          // browsers without the API. The in-map ⛶ stays the visible exit control
          // (clicking it again exits); Esc also exits natively. Targets `host`
          // itself (see the worldmap-fullscreen-hides-legend-caveat comment above)
          // so the legend/method/caveat stay visible in fullscreen too.
          try {
            if (document.fullscreenElement === host) { document.exitFullscreen(); }
            else if (host.requestFullscreen) {
              host.requestFullscreen().then(() => { b.title = t("Exit fullscreen"); b.textContent = "🗗"; })
                .catch(() => host.classList.toggle("mm-big"));
            } else { host.classList.toggle("mm-big"); }
          } catch (_e) { host.classList.toggle("mm-big"); }
        }
        else { vb = { x: 0, y: 0, w: W, h: H }; apply(); }
      }));
      if (opts && opts.onDimension) host.querySelectorAll("[data-oomap-dim]").forEach(b =>
        b.addEventListener("click", () => opts.onDimension(b.dataset.oomapDim)));
      if (opts && opts.onGranularity) host.querySelectorAll("[data-oomap-gran]").forEach(b =>
        b.addEventListener("click", () => opts.onGranularity(b.dataset.oomapGran)));
      if (opts && opts.onPlaces) { const pb = host.querySelector("[data-oomap-places]"); if (pb) pb.addEventListener("click", () => opts.onPlaces()); }
      if (opts && opts.onSignals) { const sb = host.querySelector("[data-oomap-signals]"); if (sb) sb.addEventListener("click", () => opts.onSignals()); }
      if (opts && opts.onWiki) { const wb = host.querySelector("[data-oomap-wiki]"); if (wb) wb.addEventListener("click", () => opts.onWiki()); }
      if (opts && opts.onServer) { const vb = host.querySelector("[data-oomap-server]"); if (vb) vb.addEventListener("click", () => opts.onServer()); }
      if (opts && opts.onLabels) { const lb = host.querySelector("[data-oomap-labels]"); if (lb) lb.addEventListener("click", () => opts.onLabels()); }
      if (opts && opts.onOsm) { const ob = host.querySelector("[data-oomap-osm]"); if (ob) ob.addEventListener("click", () => opts.onOsm()); }
      // The worldview is MODULE state, not a per-caller option: every map surface shows
      // the same convention, so the app cannot say two different things on two tabs.
      const rgBtn = host.querySelector("[data-oomap-regions]");
      if (rgBtn) rgBtn.addEventListener("click", () => {
        _ooMapRegionsOn = !_ooMapRegionsOn;
        try { localStorage.setItem("oo.map.regions", _ooMapRegionsOn ? "on" : "off"); }
        catch { /* private mode: the choice simply does not persist */ }
        void ooMap(host, host._ooOpts || opts);
        _ooMapRedrawOthers(host);                    // one answer across every map, as the worldview
      });
      const wvSel = host.querySelector("[data-oomap-worldview]");
      if (wvSel) wvSel.addEventListener("change", () => {
        _ooMapWorldview = wvSel.value;
        try { localStorage.setItem("oo.map.worldview", wvSel.value); }
        catch { /* private mode: the choice simply does not persist */ }
        // A FULL re-render, deliberately. The worldview changes the contested layer AND
        // the legend caveat that explains it; a partial redraw that updated one and not
        // the other would put two different statements on screen at once. This is a
        // deliberate click, not a drag frame, so the cost is not the concern the
        // focus-slider fast path exists for.
        void ooMap(host, host._ooOpts || opts);
        // ...and EVERY OTHER map already drawn, for the reason stated above the change
        // handler: one convention across surfaces. Re-rendering only this host left the
        // Sources map on "contested" after the World map was set to India (row R, R3).
        _ooMapRedrawOthers(host);
      });
      if (opts && opts.onFocus) { const fs = host.querySelector("[data-oomap-focus]"); if (fs) fs.addEventListener("input", () => opts.onFocus(+fs.value)); }
      if (opts && opts.onTimeScale) host.querySelectorAll("[data-oomap-tscale]").forEach(b =>
        b.addEventListener("click", () => opts.onTimeScale(b.dataset.oomapTscale)));
      if (opts && opts.onSignal) host.querySelectorAll("[data-oomap-sig]").forEach(g =>
        g.addEventListener("click", () => { const s = (host._ooSigVisible || [])[+g.dataset.oomapSig]; if (s) opts.onSignal(s, host._ooSigVisible || []); }));
      svg.addEventListener("wheel", e => {
        e.preventDefault();
        const m = svg.getScreenCTM().inverse(), p = svg.createSVGPoint();
        p.x = e.clientX; p.y = e.clientY; const qp = p.matrixTransform(m);
        zoom(Math.exp(e.deltaY * 0.0015), qp.x, qp.y);
      }, { passive: false });
      let drag = false, sx = 0, sy = 0;
      svg.addEventListener("mousedown", e => {
        drag = true; sx = e.clientX; sy = e.clientY; svg.style.cursor = "grabbing";
        const mv = ev => {
          if (!drag) return; const r = svg.getBoundingClientRect();
          vb.x -= (ev.clientX - sx) * vb.w / r.width; vb.y -= (ev.clientY - sy) * vb.h / r.height;
          sx = ev.clientX; sy = ev.clientY; apply();
        };
        const up = () => { drag = false; svg.style.cursor = "grab"; window.removeEventListener("mousemove", mv); window.removeEventListener("mouseup", up); };
        window.addEventListener("mousemove", mv); window.addEventListener("mouseup", up);
      });
      if (opts && opts.onCountry) svg.addEventListener("click", e => {
        if (drag) return; const el = e.target.closest("[data-iso]");
        if (el && el.dataset.iso) opts.onCountry(el.dataset.iso);
      });
    }

    // Map-tab choropleth: per-country coverage with a DIMENSION PICKER (slice 3).
    // The endpoint returns every measure per country in ONE payload, so switching
    // dimension is instant (no re-fetch) — the picker just re-colours the map.
    let _ooMapPayload = null, _ooMapDim = "sources", _ooMapGran = "country", _ooMapPlacesOn = false, _ooMapWhere = null, _ooMapLabelsOn = false;
    // Q819 step 1's layer state. ``_ooMapWikiPlaces`` is NULL until asked for and then
    // holds the payload or ``false`` -- three states, because "not asked", "asked and
    // got points" and "asked and could not read" lead to three different renders and
    // collapsing any two of them would make one of those a silent lie.
    let _ooMapWikiOn = false, _ooMapWikiPlaces = null;
    let _ooMapOsmOn = false, _ooMapOsmGeo = null, _ooMapOsmLoading = false;   // in-browser .pbf overlay (THEME-2)
    // S05-04 S6: the OSM LANE layer (osm.db, served per view under published caps). Replaces the
    // bounded preview once any country is read into the lane; the preview stays for installs
    // that only downloaded a region.
    let _ooMapOsmLaneOn = false;
    // Signals layer (slice 5a): lazily-fetched space-time events + the focus slider.
    // _ooMapTimeScale = how the slider position maps to a focus YEAR (batch F item 1):
    // "log" (default, unchanged) compresses antiquity so the recent end — where most
    // events are — gets most of the travel; "linear" is an even year-by-year sweep.
    // NEITHER is a hidden warp: the focus-year label + the tick strip name the actual
    // year at every position, so the compression is always explicit.
    let _ooMapSignalsOn = false, _ooMapSignals = null, _ooMapFocusSlider = 1000, _ooMapFocusRAF = 0, _ooMapTimeScale = "log";
    // Server-IP location layer (data-arch slice 6c): captured server IPs geolocated
    // OFFLINE, DISTINCT from the editorial Source.country choropleth. Lazily fetched.
    let _ooMapServerOn = false, _ooMapServerLoc = null;
    // World-map LENS strip (field-test Item 6): the map's lenses become first-class
    // ooSubtabs. Each lens PRESETS the existing in-map layer state (a Coverage
    // choropleth vs the Stories/Places/Server overlays); the in-map toggles still
    // fine-tune within a lens (they can COMBINE layers). The lens does not add a map
    // engine — it drives the state _renderOoMapDim already reads. "coverage" is the
    // default (always-available, no extra fetch); Stories is one click away.
    let _ooMapLens = "coverage", _ooMapLensTabs = null;
    // Story-type (kind) filter under the Stories lens: null = all kinds; a kind string
    // narrows the plotted signals to that story type. Client-side over already-fetched
    // signals (no new endpoint). Counts only, deduced — never a verdict.
    let _ooMapStoryKind = null;
    // Hazard lens state (2026-08-01 ruling 4). "Major only" starts ON so the map
    // opens on the events the strip is about; it is a DEFAULT LENS the user can
    // clear in one click, never an exclusion — the bar states that in words.
    let _ooMapHazMajorOnly = true, _ooMapHazType = null;
    const OOMAP_HAZ_MIN_MAGNITUDE = 6.0;   // mirrors alerts.DEFAULT_MIN_MAGNITUDE
    // A map signal is "major" on the SAME provider-declared facts the alert layer
    // uses: the provider's own orange/red level, or its measured magnitude.
    function _hazardSignalIsMajor(s) {
      const sev = String(s.severity || "").toLowerCase();
      if (sev === "watch" || sev === "urgent") return true;
      const m = Number(s.magnitude);
      if (isFinite(m) && s.magnitude != null && m >= OOMAP_HAZ_MIN_MAGNITUDE) return true;
      return sev === "strong" || sev === "major";
    }
    // Preset the map into a named lens: toggle the layer flags, lazily fetch that
    // lens's data (reusing the SAME endpoints the in-map toggles use — no new fetch),
    // then re-render. Fired by the ooSubtabs strip (incl. its {initial}).
    async function selectOoMapLens(key) {
      _ooMapLens = key;
      _ooMapSignalsOn = (key === "stories");
      _ooMapPlacesOn = (key === "places");
      _ooMapServerOn = (key === "servers");
      if (key !== "stories") _ooMapStoryKind = null;   // don't leak a kind filter across lenses
      try {
        if (key === "stories" && _ooMapSignals == null) {
          const d = await api("/api/timemap?limit=4000&hazards=true");
          _ooMapSignals = (d.signals || []).filter(s => typeof s.t === "number" && s.lat != null && s.lon != null);
        } else if (key === "places" && !_ooMapWhere) {
          _ooMapWhere = await api(OO_MAP_PLACES_URL);
        } else if (key === "servers" && !_ooMapServerLoc) {
          _ooMapServerLoc = await api("/api/insights/server-locations");
        }
      } catch (_e) {
        // Degrade honestly: an empty layer + the empty state, never a crash.
        if (key === "stories" && _ooMapSignals == null) _ooMapSignals = [];
        if (key === "places" && !_ooMapWhere) _ooMapWhere = { places: [] };
        if (key === "servers" && !_ooMapServerLoc) _ooMapServerLoc = { countries: [], clusters: [], unavailable: {} };
      }
      _renderOoMapLensDesc();
      _renderOoMapLensBar();
      if (_ooMapPayload) _renderOoMapDim();
    }
    // A one-line, honest description of the active lens (translated).
    // Row 398: the map asks only for places it can draw (filtered BEFORE the limit), and
    // says when the 400 it plots are not all of them.
    const OO_MAP_PLACES_URL = "/api/insights/where?limit=400&placed_only=true";
    function _ooMapPlacesCutText(w) {
      if (!w || !w.truncated || typeof w.total !== "number") return "";
      const shown = Array.isArray(w.places) ? w.places.length : 0;
      return _tfn("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(w.total, 0) });
    }
    function _renderOoMapLensDesc() {
      const el = $("oomap-lens-desc"); if (!el) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const d = {
        coverage: t("Countries shaded by a measured dimension of your corpus — no data stays un-shaded, never zero. No score."),
        stories: t("Location-based events extracted from your corpus, by type. Deduced from text — click a place to open its corpus."),
        places: t("The places your articles mention — what the corpus is about. Deduced from text, never confirmed."),
        servers: t("Where the servers we reached are located (offline geo) — a CDN edge / anycast host, not the publisher's origin; unavailable over Tor."),
      };
      const cut = _ooMapPlacesOn ? _ooMapPlacesCutText(_ooMapWhere) : "";
      el.textContent = [d[_ooMapLens] || "", cut].filter(Boolean).join(" ");
    }
    // Story-type chips under the Stories lens (field-test Item 6 incitement UI): the
    // event KINDS present in the corpus with a COUNT each, clickable to filter the
    // plotted signals to one story type. Counts only, deduced — "142 climate · 88
    // conflict" is the invitation to click in, never a ranking/score. Empty otherwise.
    function _renderOoMapLensBar() {
      const bar = $("oomap-lens-bar"); if (!bar) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      if (_ooMapLens !== "stories") { bar.innerHTML = ""; return; }
      const sig = Array.isArray(_ooMapSignals) ? _ooMapSignals : [];
      if (!sig.length) {
        bar.innerHTML = `<div class="muted">${esc(t("No located events in your corpus yet — collect more, or explore the Coverage lens."))}</div>`;
        return;
      }
      const counts = {};
      sig.forEach(s => { const k = s.kind || "article"; counts[k] = (counts[k] || 0) + 1; });
      const kinds = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
      const chip = (key, label, n, on, dot) => `<button type="button" class="tiny secondary" data-story-kind="${esc(key)}" aria-pressed="${on ? "true" : "false"}"`
        + `${on ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>`
        + (dot ? `<span style="width:8px;height:8px;border-radius:50%;background:${dot};display:inline-block;margin-right:4px;vertical-align:middle"></span>` : "")
        + `${esc(label)}${n != null ? ` <span class="muted">${esc(fmtNum(n))}</span>` : ""}</button>`;
      const allOn = _ooMapStoryKind == null;
      const chips = [chip("__all", t("All stories"), sig.length, allOn, null)]
        .concat(kinds.map(k => chip(k, kindLabel(k), counts[k], _ooMapStoryKind === k, kindColor(k))));
      // Hazard row (ruling 4): a "Major only" default lens + a hazard-TYPE filter,
      // shown only when there are hazard signals to filter. Every count is real,
      // and the caveat states that the default hides nothing permanently.
      const haz = sig.filter(s => (s.kind || "") === "hazard");
      let hazRow = "";
      if (haz.length) {
        const majorN = haz.filter(_hazardSignalIsMajor).length;
        const types = {};
        haz.forEach(s => { const k = String(s.hazard_type || "").toLowerCase(); if (k) types[k] = (types[k] || 0) + 1; });
        const tkeys = Object.keys(types).sort((a, b) => types[b] - types[a]);
        const majorChip = `<button type="button" class="tiny secondary" id="oomap-haz-major"`
          + ` aria-pressed="${_ooMapHazMajorOnly ? "true" : "false"}"`
          + `${_ooMapHazMajorOnly ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>`
          + `${esc(t("Major only"))} <span class="muted">${esc(fmtNum(majorN))}/${esc(fmtNum(haz.length))}</span></button>`;
        const typeChips = [`<button type="button" class="tiny secondary" data-haz-type="__all"`
          + ` aria-pressed="${_ooMapHazType == null ? "true" : "false"}"`
          + `${_ooMapHazType == null ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>`
          + `${esc(t("All hazard types"))}</button>`]
          .concat(tkeys.map(k => `<button type="button" class="tiny secondary" data-haz-type="${esc(k)}"`
            + ` aria-pressed="${_ooMapHazType === k ? "true" : "false"}"`
            + `${_ooMapHazType === k ? ' style="border-color:var(--accent);color:var(--accent-text)"' : ""}>`
            + `${esc(hazardTypeLabel(k))} <span class="muted">${esc(fmtNum(types[k]))}</span></button>`));
        hazRow = `<div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center;margin-top:5px">
            <span class="muted" style="font-size:12px">${ooLabelHtml(esc(t("Hazards")), "")}</span>${majorChip}${typeChips.join("")}
          </div>
          <div class="card-caveat" style="margin-top:4px">${esc(t("“Major only” is a default lens, not an exclusion: it shows provider orange/red alerts and magnitude M6+ first. Click it off to see every hazard the snapshot holds. A magnitude is the provider's measurement of size, never a statement about consequences."))}</div>`;
      }
      bar.innerHTML = `<div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center">
          <span class="muted" style="font-size:12px">${ooLabelHtml(esc(t("Story types")), "")}</span>${chips.join("")}
        </div>
        <div class="card-caveat" style="margin-top:5px">${esc(t("Story types are deduced from your corpus by event kind — counts only, never a verdict or ranking."))}</div>${hazRow}`;
      bar.querySelectorAll("[data-story-kind]").forEach(b => b.addEventListener("click", () => {
        const k = b.dataset.storyKind;
        _ooMapStoryKind = (k === "__all") ? null : k;
        _renderOoMapLensBar();
        if (_ooMapPayload) _renderOoMapDim();
      }));
      const majorBtn = bar.querySelector("#oomap-haz-major");
      if (majorBtn) majorBtn.addEventListener("click", () => {
        _ooMapHazMajorOnly = !_ooMapHazMajorOnly;
        _renderOoMapLensBar();
        if (_ooMapPayload) _renderOoMapDim();
      });
      bar.querySelectorAll("[data-haz-type]").forEach(b => b.addEventListener("click", () => {
        const k = b.dataset.hazType;
        _ooMapHazType = (k === "__all") ? null : k;
        _renderOoMapLensBar();
        if (_ooMapPayload) _renderOoMapDim();
      }));
    }
    // Aggregate the per-country values into CONTINENTS (slice 4): a SUM for counts,
    // a sentiment_n-WEIGHTED mean for tone (the honest cross-country average).
    function _ooMapContinentAgg(rows, dim) {
      const acc = {};
      rows.forEach(r => {
        const c = r.continent; if (!c) return;
        const v = r[dim.id]; if (v == null || !isFinite(v)) return;
        if (!acc[c]) acc[c] = { sum: 0, wsum: 0, wn: 0 };
        if (dim.id === "sentiment") { const n = r.sentiment_n || 0; acc[c].wsum += v * n; acc[c].wn += n; }
        else acc[c].sum += v;
      });
      const out = {};
      Object.keys(acc).forEach(c => {
        out[c] = dim.id === "sentiment"
          ? (acc[c].wn > 0 ? { value: acc[c].wsum / acc[c].wn, n: acc[c].wn } : null)
          : { value: acc[c].sum, n: null };
      });
      return out;
    }
    // tf for this file: an interpolating fallback, and a FUNCTION the i18n gate reads as
    // a tf alias (i18n_report._TF_FN_BINDING), so every frame passed through it is
    // checked for its key like any other.
    function _mapTf(str, vars) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(str, vars)
        : String(str).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m);
    }
    // A map count with its noun, ONE keyed frame per number (R14): the unit used to be
    // welded after the figure ("12 sources"), which agrees with nothing in most locales.
    function _ooMapCount(id, v) {
      const one = Number(v) === 1, n = fmtNum(v);
      if (id === "sources") return one ? _mapTf("{n} source", { n }) : _mapTf("{n} sources", { n });
      if (id === "articles") return one ? _mapTf("{n} article", { n }) : _mapTf("{n} articles", { n });
      if (id === "keywords") return one ? _mapTf("{n} mention", { n }) : _mapTf("{n} mentions", { n });
      return n;
    }
    // The offline-OSM preview's three counts, each its own one/many frame (R14).
    function _ooOsmCounts(osm) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const nP = (osm.points || []).length, nL = (osm.lines || []).length, nA = osm.areaCount || 0;
      const parts = [
        nP === 1 ? _mapTf("{n} node", { n: fmtNum(1, 0) }) : _mapTf("{n} nodes", { n: fmtNum(nP, 0) }),
        nL === 1 ? _mapTf("{n} way", { n: fmtNum(1, 0) }) : _mapTf("{n} ways", { n: fmtNum(nL, 0) }),
      ];
      if (osm.truncated) parts.push(t("preview"));
      if (nA) parts.push(nA === 1 ? _mapTf("{n} country boundary", { n: fmtNum(1, 0) }) : _mapTf("{n} country boundaries", { n: fmtNum(nA, 0) }));
      return parts.join(" · ");
    }
    // The dump reader's scan figures (R14): a count of index lines as a one/many frame,
    // and the seconds through the shared "{n} s" frame, ISOLATED -- "0.4s" read "s 0.4"
    // on an Arabic page.
    function _dumpScanned(n) {
      const v = Number(n) || 0;
      return v === 1 ? _mapTf("{n} index line scanned", { n: fmtNum(1, 0) })
        : _mapTf("{n} index lines scanned", { n: fmtNum(v, 0) });
    }
    function _dumpSecs(s) {
      const v = Number(s);
      return "\u2068" + _mapTf("{n} s", { n: isFinite(v) ? fmtNum(v, 2) : "?" }).replace(/ /g, "\u00a0") + "\u2069";
    }
    function _dumpPages(n) {
      const v = Number(n) || 0;
      return v === 1 ? _mapTf("{n} page", { n: fmtNum(1, 0) }) : _mapTf("{n} pages", { n: fmtNum(v, 0) });
    }
    function _ooMapDims() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      return [
        { id: "sources", label: t("Sources"), unit: t("sources"), scale: "sequential",
          // R773: a source is one the app collected from or may collect from now; a candidate not yet checked is not one.
          caveat: t("Sources based in each country: sites the app collected from or may collect from now. Candidates not yet checked are not counted. Counts only, no score.") },
        { id: "articles", label: t("Articles"), unit: t("articles"), scale: "sequential",
          caveat: t("Articles collected from sources in each country — counts only, no score.") },
        { id: "keywords", label: t("Keyword mentions"), unit: t("mentions"), scale: "sequential",
          caveat: t("Keyword mentions in articles from sources in each country — counts only, no score.") },
        { id: "sentiment", label: t("Mean tone"), unit: t("tone"), scale: "diverging",
          caveat: t("Mean article tone (VADER) — English-lexicon only, unreliable for other languages; only English articles are scored. Deduced, never a verdict.") },
      ];
    }
    async function _renderOoMapDim() {
      const host = $("oo-coverage-map"); if (!host || !_ooMapPayload) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const dims = _ooMapDims();
      const dim = dims.find(d => d.id === _ooMapDim) || dims[0];
      const rows = _ooMapPayload.by_country || [];
      const continentMode = _ooMapGran === "continent";
      const contAgg = continentMode ? _ooMapContinentAgg(rows, dim) : null;
      const values = {}, names = {}, points = [], rowBy = {};
      rows.forEach(r => {
        // Keyed on alpha-2, the polygons' own key; the payload's `country` is alpha-3 (Q304).
        const key = ooCountryKey(r.country);
        names[key] = ooRegionName(r.country, r.name); rowBy[key] = r;
        let v;
        if (continentMode) { const ca = r.continent && contAgg[r.continent]; if (!ca) return; v = ca.value; }
        else v = r[dim.id];
        // R773: a country whose only rows are candidates not yet checked has NO source, so it is drawn as no data and
        // never counted among the countries with data (a 0 would paint it as covered).
        if (v != null && isFinite(v) && !(dim.id === "sources" && v === 0)) {
          values[key] = v;
          if (r.lat != null && r.lon != null) points.push({ iso2: key, lat: r.lat, lon: r.lon, value: v, label: continentMode ? t(r.continent) : (ooCountryCode(r.country) || names[key]) });
        }
      });
      const nWith = Object.keys(values).length;
      // 'unlocated' is data from sources WITH NO country (only the count dims).
      const unloc = dim.id === "sentiment" ? 0 : ((_ooMapPayload.unlocated && _ooMapPayload.unlocated[dim.id]) || 0);
      // Counts as keyed one/many frames with grouped numbers (R14): "12 countries with
      // data" and "5 sources with no country" welded raw counts to English words.
      const aria = continentMode
        ? `${dim.label} — ${t("by continent")}.`
        : `${dim.label} — ${nWith === 1 ? _mapTf("{n} country with data", { n: fmtNum(1, 0) })
          : _mapTf("{n} countries with data", { n: fmtNum(nWith, 0) })}.`;
      let caveat = dim.caveat
        + (unloc ? `  ${_mapTf("{count} with no country — counted, not mapped.", { count: _ooMapCount(dim.id, unloc) })}` : "");
      const nCand = dim.id === "sources" ? (_ooMapPayload.candidates_not_checked || 0) : 0;
      if (nCand) caveat += `  ${ooLabelText(t("Candidates not yet checked"), fmtNum(nCand, 0))}.`;
      if (_ooMapPlacesOn) caveat += `  ${t("Mentioned places: deduced from text, never confirmed.")}`;
      // Server-IP layer (slice 6c): offline-geolocated captured server IPs, distinct
      // from the editorial source-country choropleth; the endpoint's own caveat travels.
      const serverPoints = (_ooMapServerOn && _ooMapServerLoc && Array.isArray(_ooMapServerLoc.countries))
        ? _ooMapServerLoc.countries.filter(c => c.lat != null && c.lon != null)
            .map(c => ({ lat: c.lat, lon: c.lon, value: c.articles,
                         label: (names[ooCountryKey(c.country)] || ooCountryCode(c.country)) })) : [];
      let serverMeta = "";
      if (_ooMapServerOn && _ooMapServerLoc) {
        caveat += `  ${_ooMapServerLoc.caveat || t("Server location is our vantage point (CDN edge / anycast), not the publisher's origin; unavailable over Tor.")}`;
        const nClusters = (_ooMapServerLoc.clusters || []).length;
        const tor = (_ooMapServerLoc.unavailable || {}).tor_or_proxy || 0;
        const bits = [];
        if (nClusters) {
          bits.push(nClusters === 1 ? _mapTf("{n} shared-host cluster", { n: fmtNum(1, 0) })
            : _mapTf("{n} shared-host clusters", { n: fmtNum(nClusters, 0) }));
        }
        if (tor) bits.push(ooLabelText(t("unavailable (Tor/proxy)"), fmtNum(tor)));
        serverMeta = bits.join(" · ");
      }
      // A signed tone is ISOLATED (W9): a leading "+"/"-" is a weak bidi character and
      // was drawn after the number on an Arabic page.
      const fmtCount = v => dim.id === "sentiment" ? _ltrIsolate((v >= 0 ? "+" : "") + fmtNum(v, 2)) : _ooMapCount(dim.id, v);
      const fmtV = (iso, v) => continentMode
        ? `${t((rowBy[iso] || {}).continent || "")} — ${fmtCount(v)}`
        : (dim.id === "sentiment"
            ? `${fmtCount(v)} · ${t("n=")}${(rowBy[iso] || {}).sentiment_n || 0}`
            : fmtCount(v));
      const srRows = continentMode
        ? Object.keys(contAgg).filter(c => contAgg[c]).sort((a, b) => contAgg[b].value - contAgg[a].value)
            .map(c => `${t(c)}: ${fmtCount(contAgg[c].value)}`)
        : undefined;
      // Q816: in continent mode the ranked table lists each CONTINENT once, with its own
      // value -- not one repeated row per country painted in that continent's colour.
      const tableRows = continentMode
        ? Object.keys(contAgg).filter(c => contAgg[c]).map(c => ({ label: t(c), value: contAgg[c].value, text: fmtCount(contAgg[c].value) }))
        : undefined;
      const overlayPoints = (_ooMapPlacesOn && _ooMapWhere && Array.isArray(_ooMapWhere.places))
        ? _ooMapWhere.places.map(p => ({ lat: p.lat, lon: p.lon, value: p.articles, label: p.name })) : [];
      // Signals layer: derive the time span from the plottable signals, map the
      // slider position to a focus YEAR, and use an adaptive window (~1/12 of the
      // span) so the slider sweeps meaningfully whatever the corpus's time range.
      let sig = _ooMapSignalsOn && Array.isArray(_ooMapSignals) ? _ooMapSignals : [];
      // Story-lens (field-test Item 6): narrow the plotted signals to one story type
      // when a kind chip is selected. Client-side over the already-fetched signals.
      if (sig.length && _ooMapStoryKind) sig = sig.filter(s => (s.kind || "article") === _ooMapStoryKind);
      // Hazard filters (2026-08-01 ruling 4). "Major only" is ON BY DEFAULT — a
      // DEFAULT LENS, not an exclusion: one click restores full recall, and the
      // bar says so. It narrows ONLY hazard signals; every other story kind is
      // untouched. The hazard-TYPE filter is the same grammar one level down.
      if (sig.length && _ooMapHazMajorOnly) {
        sig = sig.filter(s => (s.kind || "") !== "hazard" || _hazardSignalIsMajor(s));
      }
      if (sig.length && _ooMapHazType) {
        sig = sig.filter(s => (s.kind || "") !== "hazard"
          || String(s.hazard_type || "").toLowerCase() === _ooMapHazType);
      }
      let focusT = null, windowY = 0, focusSlider = _ooMapFocusSlider, focusLabel = "", focusTicks = [];
      // Hoisted out of the block below: the focus-slider handler needs it to recompute a
      // year WITHOUT a full re-render, and a block-scoped const is invisible from there.
      let yearAtFn = null;
      if (sig.length) {
        const ts = sig.map(s => s.t);
        const tmin = Math.min(...ts), tmax = Math.max(...ts), spanY = tmax - tmin;
        windowY = Math.max(5, spanY / 12);
        // Time slider (field test 2026-06-19 #14: "more recent events than medieval").
        // Map slider position -> AGE (years before the most recent). LOG compresses
        // antiquity so the recent end gets most of the travel (fine resolution) while
        // antiquity compresses; LINEAR (batch F item 1) is an even year-by-year sweep.
        // NEITHER is a hidden warp: the focus YEAR label below AND the tick strip name
        // the actual year at each slider position, so the compression is explicit.
        const _LOGB = 10;
        const ageAt = (frac) => spanY <= 0 ? 0
          : (_ooMapTimeScale === "linear"
              ? spanY * (1 - frac)
              : spanY * (Math.pow(_LOGB, 1 - frac) - 1) / (_LOGB - 1));
        const yearAt = (frac) => tmax - ageAt(frac);
        yearAtFn = yearAt;
        focusT = yearAt(focusSlider / 1000);   // 0 = oldest, 1 = most recent
        focusLabel = (typeof fmtYear === "function") ? fmtYear(focusT) : String(Math.round(focusT));
        // Honest labelled ticks: the year at 0/.25/.5/.75/1 — non-uniform in log
        // (compressed at the old end), uniform in linear — so the warp is VISIBLE.
        focusTicks = [0, 0.25, 0.5, 0.75, 1].map(frac => ({
          pos: frac,
          label: (typeof fmtYear === "function") ? fmtYear(yearAt(frac)) : String(Math.round(yearAt(frac))),
        }));
      }
      await ooMap(host, {
        values, names, points, aria, srRows, tableRows,
        scale: dim.scale, label: dim.label, unit: dim.unit,
        // The server's method sentence is a fixed string, looked up as a key (R12): it
        // rode through in English under every locale. This render is re-run on a
        // language switch (app-boot's oo:langchange), so it follows the switch too.
        method: ooSaidText(_ooMapPayload, "method"), caveat,
        dimensions: dims.map(d => ({ id: d.id, label: d.label })), activeDim: dim.id,
        onDimension: id => { _ooMapDim = id; _renderOoMapDim(); },
        granularity: _ooMapGran,
        onGranularity: g => { _ooMapGran = (g === "continent" ? "continent" : "country"); _renderOoMapDim(); },
        // Q819 step 1, OFF by default and fetched only when switched on. A layer that
        // loaded itself would spend a request on every map render for a lane most
        // installs have not turned on, and would put "0 Wikipedia places" in front of
        // an operator who never asked about them.
        wikiOn: _ooMapWikiOn, wikiPlaces: _ooMapWikiOn ? _ooMapWikiPlaces : null,
        onWiki: async () => {
          _ooMapWikiOn = !_ooMapWikiOn;
          // Asked again on every switch-on: a page that became a home or a person since the last read drops its square (R691).
          if (_ooMapWikiOn) {
            _ooMapWikiPlaces = await ooWikiPlaces(_ooMapWikiPlaces !== null);
          }
          _renderOoMapDim();
        },
        placesOn: _ooMapPlacesOn, overlayPoints,
        onPlaces: async () => {
          _ooMapPlacesOn = !_ooMapPlacesOn;
          if (_ooMapPlacesOn && !_ooMapWhere) {
            try { _ooMapWhere = await api(OO_MAP_PLACES_URL); }
            catch { _ooMapWhere = { places: [] }; }
          }
          _renderOoMapLensDesc();
          _renderOoMapDim();
        },
        signalsOn: _ooMapSignalsOn, signals: sig, focusT, windowY, focusSlider, focusLabel, focusTicks,
        timeScale: _ooMapTimeScale,
        onTimeScale: v => { _ooMapTimeScale = (v === "linear" ? "linear" : "log"); _renderOoMapDim(); },
        onSignals: async () => {
          _ooMapSignalsOn = !_ooMapSignalsOn;
          if (_ooMapSignalsOn && _ooMapSignals == null) {
            try {
              const d = await api("/api/timemap?limit=4000&hazards=true");
              _ooMapSignals = (d.signals || []).filter(s => typeof s.t === "number" && s.lat != null && s.lon != null);
            } catch { _ooMapSignals = []; }
          }
          _renderOoMapDim();
        },
        serverOn: _ooMapServerOn, serverPoints, serverMeta,
        onServer: async () => {
          _ooMapServerOn = !_ooMapServerOn;
          if (_ooMapServerOn && !_ooMapServerLoc) {
            try { _ooMapServerLoc = await api("/api/insights/server-locations"); }
            catch { _ooMapServerLoc = { countries: [], clusters: [], unavailable: {} }; }
          }
          _renderOoMapDim();
        },
        // rAF-coalesce slider drags so a fast sweep is at most one redraw per frame --
        // and make that redraw the CHEAP one. The focus moment feeds the signal markers
        // and their year label, nothing else, so rebuilding the map under them meant
        // re-projecting 229 countries (540 rings, 71,184 coordinate pairs) into fresh
        // path strings, per frame, to move a handful of circles.
        onFocus: v => {
          _ooMapFocusSlider = v;
          if (_ooMapFocusRAF) cancelAnimationFrame(_ooMapFocusRAF);
          _ooMapFocusRAF = requestAnimationFrame(() => {
            const base = host._ooOpts;
            if (!base || !yearAtFn) { _renderOoMapDim(); return; }
            const ft = yearAtFn(v / 1000);
            const fl = (typeof fmtYear === "function") ? fmtYear(ft) : String(Math.round(ft));
            // Keep the stashed opts in step, so a later full render (a dimension switch,
            // a layer toggle) starts from the moment the reader actually left it on.
            base.focusT = ft; base.focusLabel = fl; base.focusSlider = v;
            if (!_ooMapFocusRedraw(host, base)) _renderOoMapDim();
          });
        },
        onSignal: (s, visible) => _ooMapSignalDetail(s, visible, windowY),
        // Dynamic non-overlapping country labels (THEME-2), opt-in.
        labelsOn: _ooMapLabelsOn,
        onLabels: () => { _ooMapLabelsOn = !_ooMapLabelsOn; _renderOoMapDim(); },
        // In-browser OSM offline-region overlay (THEME-2): parse a DOWNLOADED
        // .osm.pbf locally (zero network) and draw its geometry. Opt-in.
        osmOn: _ooMapOsmOn, osmGeo: _ooMapOsmGeo,
        // #51: real OSM admin (country) boundaries AUGMENT the choropleth geometry
        // by ISO code (a microstate the bundled 50m map drops now gets a true shape).
        osmAreas: _ooMapOsmOn && _ooMapOsmGeo ? _ooMapOsmGeo.areas : null,
        onOsm: () => _ooMapToggleOsm(),
        osmLane: _ooMapOsmLaneOn,
        // Click a country → its coverage breakdown (THEME-2 "click-country → list").
        onCountry: iso => _ooMapCountryDetail(rowBy[(iso || "").toLowerCase()], dim, (iso || "").toLowerCase()),
        valueLabel: fmtV,
        // The map block owns its innerHTML, so every redraw wipes the docked card: put back.
        afterRender: _ooMapRestoreDetail,
      });
    }
    // Click-a-country detail (THEME-2): the per-country coverage breakdown across
    // every measured dimension (sources · articles · keyword mentions · mean tone),
    // straight from the map-coverage row (counts only, no score). The mean-tone line
    // carries the VADER English-only caveat + its n. A button opens the Sources tab
    // so the user can explore that country's sources.
    // What the detail panel under the map last showed -- a country's breakdown or one
    // signal -- so a language switch redraws it from the same objects, with no fetch
    // and no scroll. The heading's hover (DEU -> "Germany") is localised at render, so
    // without this it kept the old language beside a translated panel (2026-09-27
    // re-walk, L-3); the signal detail's dates and pills are the same class (L-6).
    // `_ooMapDetailRepaint` is true only while this redraw runs, so the redraw does not
    // scroll the page the way a click on the map does.
    let _ooMapDetailLast = null, _ooMapDetailRepaint = false;
    // WHERE THE PANEL SITS. It used to sit after the whole map block, below the ranked
    // table (365 px of it), so a click on a country scrolled the page down past the map to
    // reach the card and the reader lost the country they had just clicked (the journalist
    // walk, 2026-09-30). It now docks directly UNDER the map, so map and card are on screen
    // together. The dock is a plain move of the one host, and it is re-created when a
    // re-render of the map block wiped it (the block owns its own innerHTML).
    function _ooMapDetailHost() {
      let host = $("oo-coverage-detail");
      const wrap = (typeof document.querySelector === "function")
        ? document.querySelector("#oo-coverage-map .oomap-wrap") : null;
      if (!wrap || typeof wrap.insertAdjacentElement !== "function") return host;
      if (!host) { host = document.createElement("div"); host.id = "oo-coverage-detail"; host.style.marginTop = "8px"; }
      if (host.previousElementSibling !== wrap) wrap.insertAdjacentElement("afterend", host);
      return host;
    }
    // The clicked country is OUTLINED on the map, so the card and the shape it describes
    // are visibly the same thing. The outline is ONE stroke-only path drawn ABOVE every fill
    // (a stroke put on the shape itself is half covered by whichever neighbour is drawn
    // later, so it read 2 px on some borders and 1 px on others), copied from the current
    // `d` of the shapes that carry the country's code, so it is re-synced when the zoom
    // redraws them at another detail. It lives in the World map only: every ooMap draws an
    // `svg#oo-choro`, and a click here must not outline a country on the maps below it.
    let _ooMapSelIso = null;
    function _ooMapMarkSelected(iso) {
      _ooMapSelIso = iso || null;
      _ooMapSyncOutline();
    }
    function _ooMapOutlineD(el) {
      const d = el.getAttribute("d");
      if (d) return d;
      const cx = +el.getAttribute("cx"), cy = +el.getAttribute("cy"), r = +el.getAttribute("r");   // a microstate's centroid dot
      if (!(r > 0) || !isFinite(cx) || !isFinite(cy)) return "";
      return `M${cx - r} ${cy}a${r} ${r} 0 1 0 ${2 * r} 0a${r} ${r} 0 1 0 ${-2 * r} 0z`;
    }
    function _ooMapSyncOutline() {
      const root = $("oo-coverage-map");
      const svg = root && typeof root.querySelector === "function" ? root.querySelector("svg#oo-choro") : null;
      if (!svg) return;
      const old = svg.querySelector("#oomap-sel-outline");
      if (old) old.remove();
      if (!_ooMapSelIso) return;
      let d = "";
      svg.querySelectorAll("[data-iso]").forEach(el => {
        if (el.getAttribute("data-iso") === _ooMapSelIso && !el.hasAttribute("data-oomap-disputed")) d += _ooMapOutlineD(el) + " ";
      });
      if (!d.trim()) return;
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("id", "oomap-sel-outline");
      path.setAttribute("class", "oomap-sel");
      path.setAttribute("fill", "none");
      path.setAttribute("pointer-events", "none");
      path.setAttribute("d", d);
      const labels = svg.querySelector("#oomap-labels");
      if (labels) svg.insertBefore(path, labels); else svg.appendChild(path);
    }
    function ooMapCloseDetail() {
      const host = $("oo-coverage-detail");
      if (host) host.innerHTML = "";
      _ooMapDetailLast = null;
      _ooMapMarkSelected(null);
    }
    // After the map block re-rendered (a dimension switch, a layer, a language): the card
    // and the outline are put back from what they showed, with no fetch and no scroll.
    function _ooMapRestoreDetail() {
      if (!_ooMapDetailLast) return;
      repaintOoMapDetailFromCache();
    }
    function repaintOoMapDetailFromCache() {
      const last = _ooMapDetailLast;
      if (!last) return;
      _ooMapDetailRepaint = true;
      try {
        if (last.kind === "country") _ooMapCountryDetail(last.row, last.dim, last.iso);
        else if (last.kind === "signal") _ooMapSignalDetail(last.s, last.visible, last.win);
      } finally { _ooMapDetailRepaint = false; }
    }
    function _ooMapCountryDetail(row, dim, clickedIso) {
      const host = _ooMapDetailHost(); if (!host) return;
      const isoKey = ooCountryKey(clickedIso || (row && row.country) || "");
      _ooMapDetailLast = { kind: "country", row, dim, iso: isoKey };
      _ooMapMarkSelected(isoKey);
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const closeBtn = `<button type="button" class="tiny ghost" style="margin-inline-start:auto" aria-label="${esc(t("Close"))}" title="${esc(t("Close"))}" data-on-click="ooMapCloseDetail()">×</button>`;
      if (!row) {
        host.innerHTML = `<div class="panel" style="padding:10px 12px;background:var(--panel2);display:flex;align-items:center;gap:8px">`
          + (isoKey ? `<strong>${ooCountryCell(isoKey)}</strong> ` : "")
          + `<span class="muted">${esc(t("No coverage recorded for this country yet."))}</span>${closeBtn}</div>`;
        if (!_ooMapDetailRepaint) host.scrollIntoView({ behavior: _ooMapScrollBehavior(), block: "nearest" });
        return;
      }
      const iso = ooCountryKey(row.country || "");
      // The heading of a panel the reader OPENED: the code identifies it and the
      // title carries the name, which is the ordinary Q302 pair -- written through
      // the one cell, because the earlier `esc(ooCountryCode(iso))` printed the code
      // and never wrote the title this comment promised (L12).
      const heading = ooCountryCell(iso) || esc(ooRegionName(iso, row.name || row.country));
      const line = (label, v, extra) => (v != null && isFinite(v))
        ? `<div style="display:flex;justify-content:space-between;gap:12px"><span class="muted">${esc(label)}</span><span>${esc(fmtNum(v))}${extra ? " " + esc(extra) : ""}</span></div>` : "";
      const tone = (row.sentiment != null && isFinite(row.sentiment))
        ? `<div style="display:flex;justify-content:space-between;gap:12px"><span class="muted">${esc(t("Mean tone"))}</span><span>${esc(_ltrIsolate((row.sentiment >= 0 ? "+" : "") + fmtNum(row.sentiment, 2)))} · ${esc(t("n="))}${row.sentiment_n || 0}</span></div>` : "";
      host.innerHTML = `<div class="panel" style="padding:10px 12px;background:var(--panel2)">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <strong>${heading}</strong>${row.continent ? ` <span class="pill">${esc(t(row.continent))}</span>` : ""}${closeBtn}
        </div>
        <div style="margin-top:6px;font-size:13px;display:flex;flex-direction:column;gap:2px">
          ${line(t("Sources"), row.sources)}
          ${row.candidates ? line(t("Candidates not yet checked"), row.candidates) : ""}
          ${line(t("Articles"), row.articles)}
          ${line(t("Keyword mentions"), row.keywords)}
          ${tone}
        </div>
        ${tone ? `<div class="card-caveat" style="margin-top:5px">${esc(t("Mean tone uses the English-only VADER lexicon; non-English articles are not scored."))}</div>` : ""}
        <div class="row" style="margin-top:7px;gap:8px">
          <button class="tiny secondary" data-on-click="showTab('sources')">${esc(t("Explore sources"))}</button>
        </div>
      </div>`;
      if (!_ooMapDetailRepaint) host.scrollIntoView({ behavior: _ooMapScrollBehavior(), block: "nearest" });
    }
    // Smooth unless the reader asked the system for less motion (the shared reveal
    // pattern _exploreRevealAnalysis already follows).
    function _ooMapScrollBehavior() {
      try { return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"; }
      catch (_e) { return "smooth"; }
    }
    // Signal click-to-detail (slice 5a.2 — ported faithfully from the temporal map's
    // showTmapDetail so retiring #oo-tmap loses nothing): the event's kind/title,
    // confirmed/geocode honesty, date·place·country·coords·source, note, reference
    // link, "find coverage in your corpus", and the co-occurrence "near in space &
    // time" seed (the same honest never-a-cause framing). The chrome is keyed and the
    // dates localised (2026-09-27 re-walk, L-6); it repaints on a language switch.
    let _ooMapSigSet = [], _ooMapSigWin = 25;
    // "Near in space & time" co-occurrence is a TIGHT, FIXED window (field test
    // 2026-06-19 #14: it used the slider's focus window — ~span/12, i.e. ~166 years on
    // an antiquity→now span — so it linked events DECADES apart, a misleading
    // "co-occurrence"). Cap the time delta hard, independent of the slider: two events
    // within a couple of years AND close in space is a meaningful (still non-causal) seed.
    const _OOMAP_NEAR_YEARS = 2;
    function _ooMapSignalAt(i) { const s = _ooMapSigSet[i]; if (s) _ooMapSignalDetail(s, _ooMapSigSet, _ooMapSigWin); }
    function _ooMapNearby(s, visible, win) {
      const w = Math.min(win || _OOMAP_NEAR_YEARS, _OOMAP_NEAR_YEARS);  // never wider than the cap
      const out = [];
      (visible || []).forEach((o, idx) => {
        if (o === s) return;
        const dt = Math.abs(o.t - s.t), dlon = Math.abs(o.lon - s.lon), dlat = Math.abs(o.lat - s.lat);
        if (dt <= w && dlon <= TMAP_NEAR_DEG && dlat <= TMAP_NEAR_DEG)
          out.push({ idx, o, score: dt / (w || 1) + Math.hypot(dlon, dlat) / TMAP_NEAR_DEG });
      });
      return out.sort((a, b) => a.score - b.score).slice(0, 6);
    }
    function _ooMapSignalDetail(s, visible, win) {
      const host = _ooMapDetailHost(); if (!host || !s) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      _ooMapSigSet = visible || []; _ooMapSigWin = win || 25;
      _ooMapDetailLast = { kind: "signal", s, visible, win };
      _ooMapMarkSelected(null);   // a signal is not a country: no country stays outlined
      const url = s.url ? safeUrl(s.url) : null;
      // Item 2 (field-feedback A6, ruled): for a hazard, the composed search
      // combines TYPE + PLACE (two real, provider-asserted facts) rather than the
      // generic title/place text every other signal kind uses -- a more specific
      // corpus search than "Find coverage" alone would give.
      const cov = (s.kind === "hazard")
        ? [s.hazard_type, s.place].filter(Boolean).join(" ").trim()
        : (s.place || s.title || "").replace(/\s*\([^)]*\)\s*$/, "").trim();
      // The precision pill's WORD is keyed, like its hover already was (L-6: "≈ country"
      // read in English beside a translated hover); the panel repaints on a switch.
      const geo = s.geocode === "country" ? `<span class="pill warn" title="country-level stand-in point, not the exact spot">${esc(t("≈ country"))}</span>`
                : s.geocode === "city" ? `<span class="pill" title="placed at a known city">${esc(t("city"))}</span>` : "";
      const conf = s.source === "corpus-mention" ? `<span class="pill warn" title="a date extracted from article text">mentioned · extracted</span>`
                 : s.confirmed ? `<span class="pill ok">confirmed</span>` : `<span class="pill warn">unconfirmed / scheduled</span>`;
      // Item 2: the INTERNAL article/reader link, once the hazard has been
      // ingested as a corpus Article (article_id is null until then -- never
      // fabricated).
      const localLink = (s.kind === "hazard" && s.article_id != null)
        ? `<a href="/api/articles/${s.article_id}/view" target="_blank" rel="noopener" class="tiny secondary" style="display:inline-block;padding:4px 9px;border-radius:6px" title="${esc(t("The local, offline copy of this hazard event."))}">${esc(t("Open the local article"))}</a>`
        : "";
      host.innerHTML = `<div class="panel" style="padding:10px 12px;background:var(--panel2)">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span style="width:11px;height:11px;border-radius:50%;background:${kindColor(s.kind)};display:inline-block"></span>
          <strong>${esc(s.title)}</strong>
          <span class="pill">${esc(s.kind === "hazard" ? hazardTypeLabel(s.hazard_type) : kindLabel(s.kind))}</span> ${conf} ${geo}
        </div>
        <div class="muted" style="margin-top:5px;font-size:13px">
          ${esc(fmtDate(s))}${s.place ? ` · ${esc(s.place)}` : ""}${s.country ? ` (${ooCountryCell(s.country)})` : ""}
          · ${(+s.lat).toFixed(2)}, ${(+s.lon).toFixed(2)} · <span title="data source">${esc(s.source)}</span>
          ${s.magnitude != null ? ` · <b>M${esc(fmtNum(s.magnitude, 1))}</b>` : ""}
        </div>
        ${s.note ? `<div class="hint" style="margin-top:5px">${esc(s.note)}</div>` : ""}
        <div class="row" style="margin-top:7px;gap:8px">
          ${url ? extLink(url, t("Official / reference source ↗"), "tiny secondary", "align-self:center") : ""}
          ${localLink}
          ${cov ? `<button class="tiny secondary" data-on-click="tmapFindCoverage(${esc(JSON.stringify(cov))})">Find coverage in your corpus</button>` : ""}
        </div>
        ${(() => {
          const near = _ooMapNearby(s, _ooMapSigSet, _ooMapSigWin);
          if (!near.length) return "";
          const items = near.map(n => `<button class="tiny secondary" style="margin:2px 3px 0 0"
            data-on-click="_ooMapSignalAt(${n.idx})" title="${esc(fmtDate(n.o))}${n.o.place ? " · " + esc(n.o.place) : ""}">
            <span style="width:8px;height:8px;border-radius:50%;background:${kindColor(n.o.kind)};display:inline-block;margin-right:4px"></span>
            ${esc((n.o.title || "").slice(0, 38))} <span class="muted">${n.o.year != null ? esc(String(n.o.year)) : ""}</span></button>`).join("");
          return `<div style="margin-top:8px;border-top:1px solid var(--border);padding-top:6px">
            <div style="font-size:12px"><strong>Near in space &amp; time</strong>
              <span class="warn" title="These signals are merely close in place and time within your current window.">${esc(t("— co-occurrence, not a connection or cause. You judge."))}</span></div>
            <div style="margin-top:4px">${items}</div></div>`;
        })()}
      </div>`;
      if (!_ooMapDetailRepaint) host.scrollIntoView({ behavior: _ooMapScrollBehavior(), block: "nearest" });
    }
    // Item 3 (field-feedback A6, ruled): deep-link from the Home Alerts strip to
    // the World map, "centred on the event" -- switches to the map, selects the
    // Stories lens (the SAME lens the in-map strip already drives -- no second
    // map/engine), waits for the signal set to load, then opens the matching
    // hazard's OWN detail panel directly (a more robust "centring" than blindly
    // computing a slider position from outside the render function would be).
    async function openWorldMapAt(lat, lon, isoTime, articleId) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      showTab("timemap");
      await new Promise(r => setTimeout(r, 60));
      if (_ooMapLensTabs) _ooMapLensTabs.select("stories");
      else await selectOoMapLens("stories");
      for (let i = 0; i < 20 && _ooMapSignals == null; i++) await new Promise(r => setTimeout(r, 100));
      const sig = Array.isArray(_ooMapSignals) ? _ooMapSignals : [];
      let match = (articleId != null)
        ? sig.find(s => s.kind === "hazard" && s.article_id === articleId)
        : null;
      if (!match && lat != null && lon != null) {
        const near = sig.filter(s => s.kind === "hazard")
          .map(s => ({ s, d: Math.hypot((s.lat || 0) - lat, (s.lon || 0) - lon) }))
          .sort((a, b) => a.d - b.d)[0];
        if (near && near.d < 0.5) match = near.s;
      }
      // The default "Major only" lens must never hide the very event the user
      // clicked through to: a deep-linked below-floor event clears the filter so
      // the point is actually on the map beside its detail panel.
      if (match && _ooMapHazMajorOnly && !_hazardSignalIsMajor(match)) {
        _ooMapHazMajorOnly = false;
        _renderOoMapLensBar();
        if (_ooMapPayload) _renderOoMapDim();
      }
      if (match) _ooMapSignalDetail(match, sig, 25);
      else toast(t("This event is outside the map's current signal set."), "err");
    }
    // The Home strip's overflow line ("N more, below the M6 display floor →"):
    // open the World map on the hazard layer with the major-only lens CLEARED,
    // because the whole point of that line is to reach the events the floor did
    // not show first. Full recall is one click away, exactly as the strip says.
    async function openWorldMapHazards() {
      showTab("timemap");
      await new Promise(r => setTimeout(r, 60));
      if (_ooMapLensTabs) _ooMapLensTabs.select("stories");
      else await selectOoMapLens("stories");
      for (let i = 0; i < 20 && _ooMapSignals == null; i++) await new Promise(r => setTimeout(r, 100));
      _ooMapHazMajorOnly = false;
      _ooMapHazType = null;
      _ooMapStoryKind = "hazard";
      _renderOoMapLensBar();
      if (_ooMapPayload) _renderOoMapDim();
    }
    // Toggle the in-browser OSM offline-region overlay (THEME-2). On first enable
    // it finds a DOWNLOADED region, fetches a bounded byte PREFIX of its local
    // .osm.pbf (zero network — a file already on disk), parses it with OOPBF, and
    // resolves way refs to coordinates. Honest: a preview, capped, never fabricated.
    async function _ooMapToggleOsm() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      if (_ooMapOsmOn) { _ooMapOsmOn = false; _renderOoMapDim(); return; }
      if (_ooMapOsmLaneOn) { _ooMapOsmLaneOn = false; _renderOoMapDim(); return; }
      try {
        const lane = await api("/api/osm/lane");
        if ((lane.countries || []).some((c) => c.status === "complete")) { _ooMapOsmLaneOn = true; _renderOoMapDim(); return; }
      } catch (e) { /* no lane readable: fall back to the downloaded-region preview */ }
      if (typeof OOPBF === "undefined" || !OOPBF.parse) { toast(t("The offline-map reader is unavailable."), "err"); return; }
      if (_ooMapOsmGeo) { _ooMapOsmOn = true; _renderOoMapDim(); return; }   // already parsed; just show
      if (_ooMapOsmLoading) return;
      _ooMapOsmLoading = true;
      try {
        const dl = await api("/api/geo/downloads");
        const done = (dl.downloads || []).filter(d => d.status === "done" && d.code);
        if (!done.length) { toast(t("No map region downloaded yet — get one in Settings → OpenStreetMap."), "err"); return; }
        const code = done[0].code;
        toast(t("Reading the offline map…"));
        // BINARY fetch (the bounded prefix). Loopback file read — no network egress.
        const res = await fetch(`/api/geo/regions/${encodeURIComponent(code)}/preview?max_bytes=8388608`);
        if (!res.ok) { toast(t("Could not read the downloaded region."), "err"); return; }
        const extractDate = res.headers.get("X-OO-Region-Extract-Date") || "unknown";   // the extract's own date (row 259)
        const ab = await res.arrayBuffer();
        // Parse with tags + relations so we can also assemble admin (country)
        // boundaries (THEME-2 #51) — a higher block cap reaches the relations
        // section (they trail nodes/ways in a .pbf), maxNodes still bounds memory.
        const geo = await OOPBF.parse(ab, { maxBlocks: 48, maxNodes: 200000, withTags: true, withRelations: true });
        // Resolve way refs -> coordinates using the decoded node set (partial in a
        // bounded preview — drop a way we can't resolve, never invent a point).
        const byId = new Map(); for (const n of geo.nodes) byId.set(n.id, n);
        const lines = [];
        for (const w of geo.ways) {
          const cs = []; for (const id of w.refs) { const nd = byId.get(id); if (nd) cs.push(nd); }
          if (cs.length >= 2) lines.push(cs);
        }
        // Country (admin_level=2) boundary polygons, keyed by ISO 3166-1 alpha-2 so
        // they MERGE into the choropleth by code — replaces the bundled 50m shape /
        // centroid point for whatever country the region covers. Honest: only rings
        // we actually closed are emitted (assembleAdminAreas), never a fake border.
        const areas = (OOPBF.assembleAdminAreas ? OOPBF.assembleAdminAreas(geo) : []) || [];
        const osmAreas = {};
        for (const a of areas) { if (a && a.iso2 && a.rings && a.rings.length) osmAreas[a.iso2] = { name: a.name, rings: a.rings, source: a.source }; }
        _ooMapOsmGeo = { region: code, extractDate, points: geo.nodes, lines, truncated: geo.truncated, blocks: geo.blocks,
          areas: osmAreas, areaCount: Object.keys(osmAreas).length };
        _ooMapOsmOn = true;
        _renderOoMapDim();
      } catch (e) {
        toast(t("Could not read the downloaded region.") + " " + (e && e.message ? e.message : ""), "err");
      } finally { _ooMapOsmLoading = false; }
    }

    // B2 (F1): when the map-coverage rollup serves the payload (OO_COLUMNAR_MAP_SERVE),
    // it attaches a `basis` {source, as_of, note} disclosure so the reader knows the
    // counts are as-of the last rollup build (new sources/articles appear after the next
    // rebuild). Render it via the shared basisChip (the disc form → "cached · as of …",
    // the note in the #oo-tip hover). Renders NOTHING when basis is absent (the live
    // path) — never a fabricated staleness. A DISCLOSURE, never a score.
    function _renderMapBasis() {
      const el = $("oo-coverage-basis"); if (!el) return;
      const b = _ooMapPayload && _ooMapPayload.basis;
      el.innerHTML = b ? basisChip(null, b) : "";
    }
    async function loadOoMapCoverage() {
      const host = $("oo-coverage-map"); if (!host) return;
      loadOsmVintage();   // Q828: the OSM data's vintage line, read beside the map (not awaited)
      loadOsmCompleteness();   // S05-04 S5: analytic 1, below the map (not awaited)
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      // Row 372(b): the status lines are drawn live (ooLiveHtml); the map drawn over them lets the host go.
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        _ooMapPayload = await api("/api/insights/map-coverage");
        _renderMapBasis();   // rollup staleness disclosure, when present (else nothing)
        if (!(_ooMapPayload.by_country || []).length) {
          ooLiveHtml(host, () => `<div class="muted">${esc(t("No located sources yet — add sources with a country, or collect some articles."))}</div>`);
          return;
        }
        _renderOoMapLensDesc();
        // Fast first paint (the coverage base for the current lens), THEN wire the
        // lens strip — its {initial}/select re-applies the active lens (loading the
        // Stories/Places/Server data lazily and re-rendering). ooSubtabs returns null
        // if the nav is absent, so the map still renders without the strip.
        await _renderOoMapDim();
        if (!_ooMapLensTabs) _ooMapLensTabs = ooSubtabs($("oomap-lenses"), selectOoMapLens, {initial: _ooMapLens});
        else _ooMapLensTabs.select(_ooMapLens);
      } catch (e) {
        const why = e.message;
        ooLiveHtml(host, () => `<div class="err">${esc(t("Could not load coverage:") + " " + why)}</div>`);
      }
    }

    // What the two Insights map tables last drew. Their country hovers are localised at
    // render, so a language switch redraws them from this -- never a refetch -- or BRA
    // kept hovering "Brazil" on a French page until a reload (2026-09-27 re-walk, L-3).
    let _insMapLast = null;
    async function loadMap() {
      const days = $("map-days").value, kind = $("map-kind").value;
      try {
        const d = await api(`/api/insights/map?days=${days}&kind=${encodeURIComponent(kind)}`);
        _insMapLast = d;
        $("map-svg").innerHTML = buildMapSvg(d.cities || [], !!(d.partial && (d.skipped || []).includes("cities")));
        MAP_VB = {x: 0, y: 0, w: MAP_W, h: MAP_H}; wireMapDrag();
        _insMapTables(d);
      } catch (e) {
        toast(_failMsg("Map failed: {error}", e), "err");
        // A 503 carries the server's own reason (a scan paused on purpose, the statement deadline): put it in the
        // tables, not the "No data" an empty table reads as.
        if (e && e.status === 503 && e.message) {
          const why = `<tr><td class="muted">${esc(e.message)}</td></tr>`;
          $("map-countries").innerHTML = why; $("map-cities").innerHTML = why;
        }
      }
    }
    function _insMapTables(d) {
      // A COUNTRY row carries `code` (the stored alpha-2 the index keys on) and a CITY
      // row carries `name` + `country`, so `code` must go through the country cell --
      // printing it raw put `br`/`de` in the first column with no hover (L2).
      const rowsFor = (areas, label) => areas.length
        ? "<tr><th>" + label + "</th><th>Top keywords</th></tr>" + areas.map(a =>
            `<tr><td><strong>${a.code ? ooCountryCell(a.code) : esc(a.name)}</strong>${a.country&&a.name?` <span class="muted">${ooCountryCell(a.country)}</span>`:""}</td><td>` +
            a.top.map(t => `<span class="pill" style="cursor:pointer" translate="no" data-on-click='pickTerm(${esc(JSON.stringify(t.term))})' tabindex="0" role="button" data-on-key="Enter Space" data-on-keydown='ooPrevent(event);pickTerm(${esc(JSON.stringify(t.term))})'>${esc(t.term)} ${t.mentions}</span>`).join(" ") +
            `</td></tr>`).join("")
        : `<tr><td class="muted">No data yet: no mention in this window comes from a source with a country or city. Rows appear on their own as such articles are indexed.</td></tr>`;
      $("map-countries").innerHTML = rowsFor(d.countries || [], "Country");
      // A city list the server did not compute (`partial`, `skipped` names it) is NOT an empty one: say why, not "No data".
      $("map-cities").innerHTML = (d.partial && (d.skipped || []).includes("cities"))
        ? `<tr><td class="muted">${ooSaidHtml(d, "caveat")}</td></tr>`
        : rowsFor(d.cities || [], "City");
    }
    function repaintInsMapFromCache() {
      const box = $("map-countries");
      if (_insMapLast && box && box.querySelector("tr")) _insMapTables(_insMapLast);
    }

    // -- World map (ooMap): choropleth + space-time signals + a time slider -- //
    // Reuses the ONE projection seam (project(), Equal Earth; MAP_W/MAP_H) with its
    // own viewBox so it pans/zooms independently of the Insights map.
    const TMAP_KINDS = {
      disaster:{c:"#e5484d", l:"Disaster"}, conflict:{c:"#d6731f", l:"Conflict"},
      milestone:{c:"#7aa2f7", l:"Milestone"}, civic:{c:"#3fb950", l:"Civic"},
      space:{c:"#bf7af0", l:"Space"}, science:{c:"#1fb8c4", l:"Science"},
      climate:{c:"#2da44e", l:"Climate"}, sport:{c:"#e3b341", l:"Sport"},
      economic:{c:"#c9a227", l:"Economic"}, political:{c:"#8b949e", l:"Political"},
      technology:{c:"#58a6ff", l:"Technology"}, hazard:{c:"#f85149", l:"Hazard"},
      article:{c:"#a371f7", l:"Article"},
    };
    const kindColor = k => (TMAP_KINDS[k] || {c:"var(--muted)"}).c;
    // Translated label for a signal/story KIND (field-test Item 6): the TMAP_KINDS
    // labels are a bounded, meaningful vocabulary (Conflict · Climate · Civic …) keyed
    // ×12, so the story lens and the signals legend read in the active UI language.
    function kindLabel(k) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      return t((TMAP_KINDS[k] || {}).l || k);
    }

    const MON = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];

    // Month names and date order in the APP language (Intl, as fmtDateTime does), not
    // the English MON array: the Stories detail, the dot hovers and the slider read
    // "Aug 17, 2027" on a French, Arabic or Chinese page (2026-09-27 re-walk, L-6).
    // setUTCFullYear, never Date.UTC alone, which maps a year below 100 to 19xx -- AD 79
    // would print as 1979. A year below 1 keeps the signed number the slider always
    // showed, with only the month localised: an era suffix would silently renumber it
    // (astronomical -3000 is 3001 BC). MON stays as the fallback if Intl throws.
    function _tmapFmt(y, mon, day) {
      const lc = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      const at = (yy) => { const d = new Date(Date.UTC(2000, 0, 1)); d.setUTCFullYear(yy, mon, day || 1); return d; };
      try {
        if (y < 1) {
          const mn = new Intl.DateTimeFormat(lc, { month: "short", timeZone: "UTC" }).format(at(2001));
          return day ? `${mn} ${day}, ${y}` : `${mn} ${y}`;
        }
        const o = { year: "numeric", month: "short", timeZone: "UTC" };
        if (day) o.day = "numeric";
        return new Intl.DateTimeFormat(lc, o).format(at(y));
      } catch (_e) {
        return day ? `${MON[mon]} ${day}, ${y}` : `${MON[mon]} ${y}`;
      }
    }
    function fmtYear(t) {                          // fractional year -> "Sep 2001" (localised)
      if (t == null) return "—";
      const y = Math.floor(t), doy = Math.round((t - y) * 365);
      const d = new Date(2001, 0, 1); d.setDate(doy + 1);
      return _tmapFmt(y, d.getMonth(), 0);
    }
    function fmtDate(s) {                          // a signal's ISO date -> "Oct 24, 79" (localised)
      const m = /^(\-?\d+)-(\d{2})-(\d{2})/.exec(s.date || "");
      if (!m) return s.date || "";
      return _tmapFmt(+m[1], +m[2]-1, +m[3]);
    }

    // The honest seed of "convergence": other signals close in BOTH place and time.
    // It is co-occurrence only — never a claim of connection or cause. The reader judges.
    const TMAP_NEAR_DEG = 15;                      // ~1500 km at the equator

    // Close the space-time loop: jump to a corpus search for this place/subject.
    function tmapFindCoverage(q) {
      showTab("search");
      const i = $("q"); if (i) i.value = q;
      if (typeof doSearch === "function") doSearch();
    }

    // (UI-04, 2026-09-08) The standalone temporal map's UI panel was removed in slice 5b
    // and the Map tab has routed to loadOoMapCoverage ever since; loadTimemap/renderTimemap/
    // buildTmap*/showTmapDetail/showTmapWhereDetail/tmapNearby/the onTmap*+zoom/reset/play/
    // mentions handlers/wireTmap*/tmap*Prefs/the TMAP state null-guarded on the removed
    // #tmap-* elements and had zero live callers (loadTimemap's only caller was itself) —
    // deleted. kindColor/TMAP_KINDS/kindLabel (above) and MON/fmtYear/fmtDate/TMAP_NEAR_DEG/
    // tmapFindCoverage (this block) are the helpers ooMap's live code genuinely still calls
    // and stay; dateToT/TMAP_SPAN_OVERRIDE, which the prior version of this comment also
    // named as shared, had no live caller either on a fresh grep and were deleted with the
    // rest of the cluster.

    // -- Wikipedia change-tracking ------------------------------------------ //
    let _wikiLangsLoaded = false;
    async function loadWikiLanguages() {
      if (_wikiLangsLoaded) return;
      try {
        const d = await api("/api/wiki/languages");
        const sel = $("wiki-lang"); if (!sel) return;
        const cur = sel.value || "en";
        sel.innerHTML = "";
        // ONE flat list (invariant #1, amended 2026-06-16: no continent optgroups);
        // the native name (autonym) leads as the identifier (invariant #15).
        (d.languages || []).forEach(l => {
          const o = document.createElement("option");
          o.value = l.code; o.textContent = `${l.autonym} — ${l.name} (${l.code})`;
          sel.appendChild(o);
        });
        sel.value = cur; if (!sel.value) sel.value = "en";
        _wikiLangsLoaded = true;
      } catch (e) { /* keep the en default */ }
    }

    async function loadWiki() {
      loadWikiLanguages();
      try { renderWikiStatus(await api("/api/wiki/status")); }
      catch (e) { if (!_wikiStatusBuilt) $("wiki-status").textContent = _failMsg("Status unavailable: {error}", e); }
      loadWikiPages(); loadWikiChanges();
    }

    // Row 372(b): the last dump list drawn, so app-map.js's oo:langchange listener redraws the table from it (its held
    // pills and resume label are t() output) without a second request.
    let _wikiDumpsLast = null;
    async function loadWikiDumps() {
      // Populate #dumpread-wiki (the readable editions) BEFORE the dump-FTS status renders:
      // _renderDumpIndexStatus reads those options for the "Edition to index" select, so a
      // race (index status resolving first) would otherwise leave that select empty on first
      // open until the panel is re-opened.
      await loadReadableDumps();
      loadDumpIndexStatus();  // + the full-text index status (indexed editions, build state)
      try {
        _wikiDumpsLast = await api("/api/wiki/dumps");
        _renderWikiDumps(_wikiDumpsLast);
      } catch (e) { /* dumps optional */ }
    }
    function _renderWikiDumps(d) {
      const t = $("dump-table"); if (!t) return;
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // R768/R769: a download HELD by a transport change says why (the reason on hover); the queue's ONE control resumes it
      const heldWhy = {settings: ["Held because the safety settings could not be read: nothing is sent until they can be read again. Resume the queue once they can be read.", "Held: the settings could not be read"], unprotected: ["Held because protected mode was switched off: this download had started, or was queued, through your proxy. It does not go on over the direct connection until you resume the queue.", "Held: protected mode was switched off"], proxy: ["Held because the proxy was changed: this download had started, or was queued, through another proxy. Resume the queue to download it through the proxy now set.", "Held: the proxy was changed"], unverified: ["Held because the app cannot confirm the transport this download was queued under: it was queued before the app was restarted or updated. Resume the queue to download it through the transport now in force.", "Held: queued before a restart"]};
      const held = (e) => {
        if (e.status !== "queued" || !e.held_by) return "";
        const [long, short] = heldWhy[e.held_by] || ["Held because protected mode was switched on: this download had started, or was queued, over a direct connection. Resume the queue to download it through your proxy.", "Held: protected mode was switched on"];
        return ` <span class="pill warn" title="${esc(tr(long))}">${esc(tr(short))}</span>`;
      };
      if (!d.downloads.length) { t.innerHTML = `<tr><td class="muted">No offline downloads.</td></tr>`; return; }
      // Row 821: ONE "Resume all" over every paused, failed or held download (the transport named first, R772), and the
      // automatic retry's "Retrying in {n} min (attempt {k} of {max})" beside a transient failure.
      const stuck = d.downloads.filter(e => e.status === "paused" || e.status === "error" || held(e));
      const allBtn = stuck.length ? _resumeAllButton(tr, stuck, "wiki") : "";  // this panel's dumps only; the task manager's is global
      const retry = (e) => (e.status === "error" && e.retry_in_s != null) ? ` <span class="muted">${esc(_retryLine(tr, e))}</span>` : "";
      t.innerHTML = (allBtn ? `<tr><td colspan="4">${allBtn}</td></tr>` : "") +
        "<tr><th>Edition</th><th>Progress</th><th>Status</th><th><span class='sr-only'>Actions</span></th></tr>" +
        d.downloads.map(e => `<tr>
          <td><strong>${esc(e.wiki)}</strong> <span class="muted">${esc(e.kind)}</span></td>
          <td>${humanBytes(e.downloaded_bytes)}${e.total_bytes?` / ${humanBytes(e.total_bytes)} (${e.percent}%)`:""}</td>
          <td><span class="pill ${e.status==='done'?'ok':e.status==='error'?'err':e.status==='downloading'?'':'warn'}">${esc(e.status)}</span>${held(e)}${e.error?` <span class="muted">${esc(e.error)}</span>`:""}${retry(e)}</td>
          <td style="white-space:nowrap">
            ${(e.status==='error' && e.retry_in_s != null)?`<button class="tiny secondary" data-on-click="pauseDump(${esc(JSON.stringify(e.key))})">Pause</button> <button class="tiny secondary" data-on-click="startDump(${esc(JSON.stringify(e.wiki))})">Resume</button>`:
              e.status==='downloading'?`<button class="tiny secondary" data-on-click="pauseDump(${esc(JSON.stringify(e.key))})">Pause</button>`:
              held(e)?`<button class="tiny secondary" title="${esc(tr("Resume every held download, in queue order, through the transport now in force."))}" data-on-click="jobResumeQueue(${esc(JSON.stringify(e.resume_token || ""))})">${esc(_resumeQueueLabel(tr, e.resume_transport))}</button>`:
              (e.status!=='done'?`<button class="tiny secondary" data-on-click="startDump(${esc(JSON.stringify(e.wiki))})">Resume</button>`:"")}
            <button class="tiny danger" data-on-click="deleteDump(${esc(JSON.stringify(e.key))})">Delete</button>
          </td></tr>`).join("");
    }

    function dumpSelected() {                      // multi-select (maintainer 2026-06-11)
      return [...$("dump-lang").selectedOptions].map(o => o.value).filter(Boolean);
    }
    // --- Exact dump sizes: ONE consented read for the whole selection ------ //
    // Replaces the old per-edition "Estimate size" button, which had three
    // defects: it egressed to dumps.wikimedia.org with NO network-consent popup
    // (invariant #14 gates every other action on this surface); it read only
    // dumpSelected()[0] though the picker is multi-select, silently defaulting
    // to "en" when nothing was selected; and every failure -- airplane mode
    // included -- printed the same "size check failed", so a refusal by THIS
    // machine read as a dump host that would not answer.
    //
    // Exact readings live here so they survive re-filtering the picker, and
    // renderWikiLanguages prefers them over the bundled dated estimate. The
    // bundled table stays: it is what makes the picker informative with zero
    // network (zero-network boot / airplane mode intact).
    // `_dumpExactSizes` is DECLARED in app-settings.js (loaded first, and where
    // renderWikiLanguages reads it); this module only writes into it. The
    // app-*.js modules share one global lexical scope, and putting the `let`
    // beside its reader keeps a source-extracting node suite from meeting a
    // binding whose declaring module it never loaded.

    function _dumpSizeReason(t, reason) {
      if (reason === "airplane") return t("airplane mode is on — nothing was sent");
      if (reason === "unreachable") return t("the dump host did not answer");
      if (reason === "no-content-length") return t("the host published no size");
      if (reason === "invalid-edition") return t("not a usable edition code");
      return t("No size could be read.");
    }

    // Row 352 fix: the estimate line is drawn from the LAST state (index.html marks #dump-estimate
    // data-i18n-dyn), so a language switch repaints it from the oo:langchange listener without a
    // second request to the dump host. Never fetches.
    let _dumpEstState = null;
    function _dumpEstimatePaint() {
      const out = $("dump-estimate");
      const st = _dumpEstState;
      if (!out || !st) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (st.kind === "pick") { out.textContent = t("Select one or more editions first."); return; }
      if (st.kind === "reading") { out.textContent = t("Reading exact sizes…"); return; }
      if (st.kind === "error") { out.textContent = ooLabelText(t("Could not read the sizes"), st.message); return; }
      const ok = [], bad = [];
      st.rows.forEach(r => {
        if (r.size_bytes != null) ok.push(`${r.wiki} ${_fmtBytes(r.size_bytes)}`);
        else bad.push(`${r.wiki} — ${_dumpSizeReason(t, r.reason)}`);
      });
      // label:value, never an interpolated sentence — a sentence with a count
      // in it cannot conjugate, and every locale is correct by construction
      // when the label carries the meaning and the data sits beside it.
      const parts = [];
      if (ok.length) parts.push(ooLabelText(t("Read from the dump host"), ok.join(" · ")));
      if (bad.length) parts.push(ooLabelText(t("Could not be read"), bad.join(" · ")));
      if (st.over.length) parts.push(ooLabelText(t("Not attempted (batch limit)"), st.over.join(", ")));
      out.textContent = parts.join(" — ") || t("No size could be read.");
    }
    function _dumpEstimateSet(st) { _dumpEstState = st; _dumpEstimatePaint(); }

    async function refreshDumpSizes() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const picked = dumpSelected();
      if (!picked.length) {
        // Never silently probe a default edition the operator did not choose.
        _dumpEstimateSet({kind: "pick"});
        return;
      }
      // The ONE network-consent popup (invariant #14): this reads live sizes
      // from dumps.wikimedia.org, so it is an offline->online transition like
      // any other and must never slip past the gate.
      if (!await ensureOnline(t("Read the exact current size of the selected Wikipedia dumps"))) return;
      _dumpEstimateSet({kind: "reading"});
      try {
        const d = await api(`/api/wiki/dumps/sizes?wikis=${encodeURIComponent(picked.join(","))}`, {method: "POST"});
        const rows = d.sizes || [];
        rows.forEach(r => {
          if (r.size_bytes != null) _dumpExactSizes[r.wiki] = r.size_bytes;
          else delete _dumpExactSizes[r.wiki];
        });
        // The cap bounds which editions were READ; it never bounds what is
        // reported, so the un-probed remainder is named rather than dropped.
        _dumpEstimateSet({kind: "done", rows, over: (d.not_probed || [])});
        renderWikiLanguages();   // repaint the picker with the exact figures
      } catch (e) {
        _dumpEstimateSet({kind: "error", message: e.message});
      }
    }

    // Audit finding 2026-07-17 (L5): a shared, clear-before-set poll timer -- mirrors
    // the established _llmPullStartPoll pattern. Without
    // this, starting several dump downloads in quick succession (the multi-edition
    // picker loop just below calls startDump once per edition, sequentially awaited
    // but each spawning its OWN fire-and-forget poller) stacked one independent 3s
    // poller per start -- a polling-storm repeat of the 2026-06-27/07-01 item-F5 family.
    let _dumpPollTimer = null;
    function _dumpStartPoll() {
      if (_dumpPollTimer) clearInterval(_dumpPollTimer);
      let n = 0;
      _dumpPollTimer = setInterval(() => {
        loadWikiDumps();
        if (++n > 40) { clearInterval(_dumpPollTimer); _dumpPollTimer = null; }
      }, 3000);
    }
    async function startDump(wiki) {
      // Several selected editions download sequentially (one polite queue).
      const picks = wiki ? [wiki] : dumpSelected();
      if (picks.length > 1) {
        for (const code of picks) await startDump(code);
        return;
      }
      const w = picks[0] || "en";
      if (!wiki && !confirm(`Download the ${w} current-text dump? This can be very large (tens of GB for big editions).`)) return;
      if (!await ensureOnline(((window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x))("Download a Wikipedia dump"))) return;
      try { await api("/api/wiki/dumps/start", {method:"POST", body: JSON.stringify({wiki: w})});
        toast("Download started."); loadWikiDumps();
        _dumpStartPoll();  // refresh progress a few times
      } catch (e) { toast(_failMsg("Start failed: {error}", e), "err"); }
    }
    async function pauseDump(key) {
      try { await api("/api/wiki/dumps/pause?key="+encodeURIComponent(key), {method:"POST"}); loadWikiDumps(); }
      catch (e) { toast(_failMsg("Pause failed: {error}", e), "err"); }
    }
    async function deleteDump(key) {
      if (!confirm("Delete this download and its file?")) return;
      try { await api("/api/wiki/dumps?key="+encodeURIComponent(key), {method:"DELETE"}); loadWikiDumps(); }
      catch (e) { toast(_failMsg("Delete failed: {error}", e), "err"); }
    }

    // -- Offline map: OSM region downloads (Group M) ------------------------- //
    // Mirrors the Wikipedia dump UI: a zero-network catalogue picker (size = a
    // DATED estimate, exact size read on download) + a resumable download-job
    // table. Starting a download is a NETWORK action, so it passes the ONE consent
    // popup (ensureOnline, invariant #14) and is refused while airplane mode is on
    // (the backend's guarded factory enforces the kill switch too).
    // ONE merged list (maintainer 2026-06-21): every region with its LIVE download
    // state — not-downloaded · queued · downloading (% + bar) · paused · downloaded ✓ —
    // joined from the catalogue + the downloads manager, so the two old separate lists
    // (catalogue + a jobs table) are assembled into one. Clicking a button gives instant
    // feedback. "Whole planet" downloads only the continents you DON'T already have.
    let _osmRegions = [], _osmDownloads = [];
    let _osmListDrawn = false;   // row 372(b): the region list is on screen, so a language switch redraws it
    async function loadOsmMap() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const list = $("osm-region-list"); if (!list) return;
      try {
        const [rg, dl] = await Promise.all([
          api("/api/geo/regions"),
          api("/api/geo/downloads").catch(() => ({ downloads: [] })),
        ]);
        _osmRegions = rg.regions || [];
        const had = new Set(_osmDownloads.filter((d) => d.status === "done").map((d) => d.code));
        const first = !_osmListDrawn;
        _osmDownloads = dl.downloads || [];
        // Row 1365: a download that has just ended changes what the country rows offer, and those come from the picker.
        const ended = !first && _osmDownloads.some((d) => d.status === "done" && !had.has(d.code));
        const note = $("osm-size-note"), asof = $("osm-size-asof");
        if (note && asof && rg.size_estimate_as_of) { asof.textContent = rg.size_estimate_as_of; note.hidden = false; }
        _renderOsmList();
        const live = _osmDlLive(), waits = _osmReadWaits();
        // A country still waiting for a download that no longer runs: its read is starting, or was refused, and the picker knows which.
        if (ended || (waits && !live)) loadOsmPicker(); else _renderOsmPicker();
        if (live || waits) _osmPollStart();   // also after a reload of the page, where no press started it
        _renderOsmHistory();
      } catch (e) {
        _osmListDrawn = false;   // the listener's repaint must not draw the last list over this line
        ooLiveHtml(list, () => `<div class="muted">${esc(t("Could not load regions."))}</div>`);
      }
      const tbl = $("osm-dl-table"); if (tbl) tbl.innerHTML = "";   // merged into the list above
    }
    // Legacy callers (start/pause/delete pollers) refresh the merged list.
    function loadOsmDownloads() { return loadOsmMap(); }

    function _osmDlByCode() { const m = {}; for (const d of _osmDownloads) m[d.code] = d; return m; }
    function _osmContinents() { return _osmRegions.filter((r) => r.code !== "planet"); }

    function _renderOsmList() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const list = $("osm-region-list"); if (!list) return;
      const byCode = _osmDlByCode();
      const continents = _osmContinents();
      const doneCodes = new Set(continents.filter((r) => (byCode[r.code] || {}).status === "done").map((r) => r.code));
      const rows = _osmRegions.map((r) => {
        const d = byCode[r.code], isPlanet = r.code === "planet";
        const meta = `<span class="muted">· ~${humanBytes(r.size_estimate_bytes)} · ${esc(r.continent)}</span>`;
        let stateHtml = "", actions = "";
        if (isPlanet) {
          const missing = continents.filter((c) => !doneCodes.has(c.code));
          if (!missing.length) stateHtml = `<span class="pill ok">${esc(t("All continents downloaded"))} ✓</span>`;
          else {
            stateHtml = `<span class="muted">${doneCodes.size}/${continents.length} ${esc(t("continents"))}</span>`;
            actions = `<button class="tiny danger" data-on-click="startPlanetDownload(this)">${esc(t("Download missing continents"))}</button>`;
          }
        } else if (!d) {
          actions = `<button class="tiny danger" data-on-click="startOsmDownload(${esc(JSON.stringify(r.code))}, this)">${esc(t("Download"))}</button>`;
        } else if (d.status === "downloading") {
          const pct = (d.percent != null) ? d.percent : (d.total_bytes ? Math.floor(100 * d.downloaded_bytes / d.total_bytes) : 0);
          stateHtml = `<span class="pill">${esc(t("Downloading"))} ${ooLtrIsolate(pct + "%")}</span>`
            + `<progress max="100" value="${pct}" style="width:110px;vertical-align:middle"></progress>`
            + `<span class="muted" style="font-size:12px">${humanBytes(d.downloaded_bytes)}${d.total_bytes ? ` / ${humanBytes(d.total_bytes)}` : ""}</span>`;
          actions = `<button class="tiny secondary" data-on-click="pauseOsm(${esc(JSON.stringify(d.key))})">${esc(t("Pause"))}</button>`;
        } else if (d.status === "queued") {
          const qpos = d.queue_position;
          const queued = _osmDownloads.filter((x) => x.status === "queued" && x.queue_position != null)
            .sort((a, b) => a.queue_position - b.queue_position).map((x) => x.key);
          const qi = queued.indexOf(d.key);
          stateHtml = `<span class="pill warn">${esc(t("Queued"))}${qpos ? ` #${qpos}` : ""}</span>`;
          if (qi > 0) actions += `<button class="tiny secondary" data-on-click="osmMove(${esc(JSON.stringify(d.key))}, -1)" title="${esc(t("Move earlier in the queue"))}">↑</button> `;
          if (qi >= 0 && qi < queued.length - 1) actions += `<button class="tiny secondary" data-on-click="osmMove(${esc(JSON.stringify(d.key))}, 1)" title="${esc(t("Move later in the queue"))}">↓</button> `;
          actions += `<button class="tiny secondary" data-on-click="deleteOsm(${esc(JSON.stringify(d.key))})">${esc(t("Cancel"))}</button>`;
        } else if (d.status === "done") {
          stateHtml = `<span class="pill ok">${esc(t("Downloaded"))} ✓ <span class="muted">${humanBytes(d.downloaded_bytes || d.total_bytes || r.size_estimate_bytes)}</span></span>`;
          actions = `<button class="tiny danger" data-on-click="deleteOsm(${esc(JSON.stringify(d.key))})">${esc(t("Delete"))}</button>`;
        } else {   // paused | error
          stateHtml = `<span class="pill ${d.status === "error" ? "err" : "warn"}">${esc(t(d.status))}</span>${d.error ? ` <span class="muted">${esc(d.error)}</span>` : ""}`;
          actions = `<button class="tiny secondary" data-on-click="resumeOsm(${esc(JSON.stringify(d.code))}, this)">${esc(t("Resume"))}</button>`
            + ` <button class="tiny danger" data-on-click="deleteOsm(${esc(JSON.stringify(d.key))})">${esc(t("Delete"))}</button>`;
        }
        return `<div class="osm-region-row">
          <span class="osm-region-name"><strong>${esc(r.name)}</strong> ${meta}${isPlanet ? ` <span class="muted">— ${esc(t("downloads each continent you don't have yet"))}</span>` : ""}</span>
          <span style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">${stateHtml} ${actions}</span>
        </div>`;
      }).join("");
      list.innerHTML = rows || `<div class="muted">${esc(t("No regions."))}</div>`;
      _osmListDrawn = true;
    }

    // Audit finding 2026-07-17 (L5): a shared, clear-before-set poll timer -- mirrors
    // the established _llmPullStartPoll pattern. Without
    // this, clicking Download on several regions in quick succession (a real user
    // action the merged region-list UI invites -- each click calls startOsmDownload,
    // which calls _osmPoll) stacked one independent 3s poller per click -- a
    // polling-storm repeat of the 2026-06-27/07-01 item-F5 family.
    let _osmPollTimer = null;
    function _osmDlLive() { return _osmDownloads.some((d) => d.status === "downloading" || d.status === "queued"); }
    function _osmReadWaits() { return ((_osmPicker || {}).selected || []).some((r) => r.read_after_download); }
    function _osmPoll() {
      if (_osmPollTimer) clearInterval(_osmPollTimer);
      _osmPollTimer = null;
      _osmPollStart();
      loadOsmMap();
    }
    function _osmPollStart() {
      if (_osmPollTimer) return;
      let n = 0;
      _osmPollTimer = setInterval(() => {
        // Two minutes at every three seconds, then slower for as long as a download runs: a continent takes hours, and its end is news.
        const live = _osmDlLive() || _osmReadWaits();
        if (++n > 40 && !live) { clearInterval(_osmPollTimer); _osmPollTimer = null; return; }
        const list = $("osm-region-list");
        if (n > 40 && (n % 5 || !list || list.offsetParent === null)) return;
        loadOsmMap();
      }, 3000);
    }
    // Row 372(b) review: while a start is in flight its button stays disabled; a language switch does not redraw the
    // region list over it (the poll that follows the start redraws it).
    let _osmStartsInFlight = 0;
    async function startOsmDownload(code, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const c = code || "";
      if (!c) return;
      _osmStartsInFlight++;
      try {
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Starting…")); }   // instant feedback
      // No extra "are you sure" confirm (field test 2026-06-19 #15): the size is shown in
      // the row; the ONE network-consent popup (ensureOnline) is the only gate that matters.
      if (!await ensureOnline(t("Download an offline map region"))) { loadOsmMap(); return; }
      try {
        await api("/api/geo/downloads/start", { method: "POST", body: JSON.stringify({ code: c }) });
        toast(t("Download started.")); _osmPoll();
      } catch (e) { toast(_failMsg("Start failed: {error}", e), "err"); loadOsmMap(); }
      } finally { _osmStartsInFlight--; }
    }
    function resumeOsm(code, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Resuming…")); }
      return startOsmDownload(code);
    }
    // "Whole planet" = download every continent you don't already hold (skips the
    // downloaded ones — maintainer 2026-06-21: never re-fetch parts you already have).
    // The continent extracts together cover the planet, so this is the same coverage
    // WITHOUT re-downloading (a single monolithic planet file cannot skip parts).
    async function startPlanetDownload(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _osmStartsInFlight++;
      try {
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Starting…")); }
      if (!await ensureOnline(t("Download the offline world map"))) { loadOsmMap(); return; }
      const byCode = _osmDlByCode();
      const busy = (c) => { const s = (byCode[c.code] || {}).status; return s === "done" || s === "downloading" || s === "queued"; };
      const continents = _osmContinents();
      const todo = continents.filter((c) => !busy(c)), skip = continents.filter(busy);
      if (!todo.length) { toast(t("All continents are already downloaded or in progress.")); loadOsmMap(); return; }
      let started = 0;
      for (const c of todo) {
        try { await api("/api/geo/downloads/start", { method: "POST", body: JSON.stringify({ code: c.code }) }); started++; }
        catch (e) { /* one region failing must not abort the rest */ }
      }
      toast(`${t("Queued")} ${started} ${t("regions")}${skip.length ? ` · ${skip.length} ${t("already present")}` : ""}`);
      _osmPoll();
      } finally { _osmStartsInFlight--; }
    }
    // Reorder a QUEUED region download (same prioritisation control as the task
    // manager's dump/OSM reorder). Optimistic: renumber the cached queue + repaint
    // immediately, THEN persist via the geo reorder endpoint, THEN reconcile.
    async function osmMove(key, dir) {
      const queued = _osmDownloads.filter((x) => x.status === "queued" && x.queue_position != null)
        .sort((a, b) => a.queue_position - b.queue_position);
      const i = queued.findIndex((x) => x.key === key);
      const j = i + dir;
      if (i < 0 || j < 0 || j >= queued.length) return;
      [queued[i], queued[j]] = [queued[j], queued[i]];
      queued.forEach((x, k) => { x.queue_position = k + 1; });   // optimistic renumber
      _renderOsmList();
      try {
        await api("/api/geo/downloads/reorder", { method: "POST", body: JSON.stringify({ keys: queued.map((x) => x.key) }) });
      } catch (e) { /* reconcile from backend truth */ }
      loadOsmMap();
    }
    async function pauseOsm(key) {
      try { await api("/api/geo/downloads/pause?key=" + encodeURIComponent(key), { method: "POST" }); loadOsmMap(); }
      catch (e) { toast(_failMsg("Pause failed: {error}", e), "err"); }
    }
    async function deleteOsm(key) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Delete this download and its file?"))) return;
      try { await api("/api/geo/downloads?key=" + encodeURIComponent(key), { method: "DELETE" }); loadOsmMap(); }
      catch (e) { toast(_failMsg("Delete failed: {error}", e), "err"); }
    }

    // -- The OSM lane's country picker (S05-04 S3; Q807 = a, Q806 = b, Q824 = a, Q828 = a). --- //
    // OFF until a country is chosen. Suggestions come from the interface language the page
    // reports, never the IP address. Each country shows its CONTINENT extract (Q806) with the
    // catalogue's dated size and the estimated daily change file BEFORE it is chosen, both
    // labelled estimates with the method in the hover. Choosing writes one local setting
    // (PUT /api/osm/countries); the download is the region job above, started through
    // startOsmDownload -> ensureOnline (the ONE online consent). A download the kill switch
    // refused reads "paused: airplane mode is on" -- the refusal by name, never a bare
    // "paused" pointing at someone else's server.
    let _osmPicker = null, _osmLane = null;
    async function loadOsmPicker() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("osm-pick-state"); if (!host) return;
      const lang = (window.OOI18N && OOI18N.current) ? OOI18N.current() : "en";
      try {
        // The jobs first: one that ends between the two answers then still counts as running, and the next tick asks for the rows again.
        await _osmLoadReads().catch(() => {});   // the buttons still draw; the next tick or press asks again
        const [p, lane] = await Promise.all([
          api("/api/osm/picker?lang=" + encodeURIComponent(lang)),
          api("/api/osm/lane").catch(() => null),
        ]);
        _osmPicker = p; _osmLane = lane;
        _renderOsmPicker();
        loadOsmHistory();
      } catch (e) { host.innerHTML = `<div class="muted">${esc(t("Could not load the country choice."))}</div>`; }
    }
    // ONE label for a country anywhere in the picker: the name in the reader's language with the
    // alpha-3 code beside it (the pickers' convention, Q302/Q308), the server's English name as
    // the fallback when the browser has no region names.
    // Row 279: one line when the language-to-country list (configs/language_countries.yml) was not read as a list
    // with countries ("" when it was). Absent, empty and unreadable are three different facts and are said apart.
    function osmFloorLine(fl, t) {
      const st = fl && fl.state;
      if (!st || st === "present") return "";
      if (st === "absent") return t("The language-to-country list was not found on this install, so no country is counted from it.");
      if (st === "empty") return t("The language-to-country list on this install was read and lists no country.");
      return t("The language-to-country list on this install could not be read, so no country is counted from it.");
    }
    function _osmPickLabel(cc, fallback) {
      const code = ooCountryCode(cc), name = ooCountryName(cc, fallback || "");
      return name && name !== code ? `${name} (${code})` : (code || fallback || cc);
    }
    function _osmLaneByA3() {
      const m = {};
      for (const c of ((_osmLane || {}).countries || [])) m[c.alpha3] = c;
      return m;
    }
    function _osmSizeEstimate(bytes) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const hover = osmTf("Estimate from a dated catalogue, reviewed {date}; the exact size is read from the mirror when the download starts.", { date: (_osmPicker || {}).size_as_of || "" });
      return `~${humanBytes(bytes)} <span class="muted" title="${esc(hover)}">${esc(t("estimate"))}</span>`;
    }
    function _osmDiffEstimate(bytes) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const d = (_osmPicker || {}).diff || {};
      if (bytes == null) return `<span class="muted">—</span>`;
      const hover = `${t(d.method || "")} ${t(d.caveat || "")}`.trim();
      return `~${humanBytes(bytes)} ${esc(t("a day"))} <span class="muted" title="${esc(hover)}">${esc(t("estimate"))}</span>`;
    }
    // Row 278 (Q824): once daily change files are applied for a chosen country, the size measured here leads and the estimate
    // moves to the hover; without a measurement the estimate stays as it was, and the reason it is not measured is in the hover.
    // A missing figure is never drawn as 0.
    function _osmDiffCell(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const d = (_osmPicker || {}).diff || {};
      const m = r && r.diff_measured;
      const estimate = r && r.diff_daily_estimate_bytes != null
        ? osmTf("Before the first daily update: about {size} a day (estimate).", { size: humanBytes(r.diff_daily_estimate_bytes) })
          + ` ${t(d.method || "")} ${t(d.caveat || "")}`
        : "";
      if (!m || m.median_bytes == null) {
        const cell = _osmDiffEstimate(r ? r.diff_daily_estimate_bytes : null);
        const why = r && r.diff_measured_reason ? t(r.diff_measured_reason) : "";
        return why ? `${cell} <span class="muted" title="${esc(why)}">${esc(t("not measured yet"))}</span>` : cell;
      }
      const label = m.through
        ? osmTf("measured here: {n} files, through {date}", { n: m.files_measured, date: ooIsoDate(m.through) })
        : osmTf("measured here: {n} files", { n: m.files_measured });
      const hover = `${t(m.method || "")} ${estimate}`.trim();
      return `${humanBytes(m.median_bytes)} ${esc(t("a file"))} <span class="muted" title="${esc(hover)}">${esc(label)}</span>`;
    }
    function _osmPickDownloadCell(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!r.extract) return `<span class="muted">${esc(t(r.extract_reason || ""))}</span>`;
      const code = r.extract.code, d = _osmDlByCode()[code];
      const btn = (label, fn) => `<button class="tiny secondary" data-on-click="${fn}(${esc(JSON.stringify(code))}, this)">${esc(t(label))}</button>`;
      if (!d) return btn("Download", "startOsmDownload");
      if (d.status === "done") return `<span class="pill ok">${esc(t("Downloaded"))} ✓</span>`;
      if (d.status === "downloading") return `<span class="pill">${esc(t("Downloading"))} ${ooLtrIsolate((d.percent || 0) + "%")}</span>`;
      // R768/R769: held by a transport change; the hover says why, and the queue's ONE control resumes it
      const heldBtn = `<button class="tiny secondary" title="${esc(t("Resume every held download, in queue order, through the transport now in force."))}" data-on-click="jobResumeQueue(${esc(JSON.stringify(d.resume_token || ""))})">${esc(_resumeQueueLabel(t, d.resume_transport))}</button>`;
      if (d.status === "queued" && d.held_by === "settings") return `<span class="pill warn" title="${esc(t("Held because the safety settings could not be read: nothing is sent until they can be read again. Resume the queue once they can be read."))}">${esc(t("Held: the settings could not be read"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "unprotected") return `<span class="pill warn" title="${esc(t("Held because protected mode was switched off: this download had started, or was queued, through your proxy. It does not go on over the direct connection until you resume the queue."))}">${esc(t("Held: protected mode was switched off"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "proxy") return `<span class="pill warn" title="${esc(t("Held because the proxy was changed: this download had started, or was queued, through another proxy. Resume the queue to download it through the proxy now set."))}">${esc(t("Held: the proxy was changed"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "unverified") return `<span class="pill warn" title="${esc(t("Held because the app cannot confirm the transport this download was queued under: it was queued before the app was restarted or updated. Resume the queue to download it through the transport now in force."))}">${esc(t("Held: queued before a restart"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by) return `<span class="pill warn" title="${esc(t("Held because protected mode was switched on: this download had started, or was queued, over a direct connection. Resume the queue to download it through your proxy."))}">${esc(t("Held: protected mode was switched on"))}</span> ${heldBtn}`;
      if (d.status === "queued") return `<span class="pill warn">${esc(t("Queued"))}</span>`;
      if (d.status === "paused" && d.paused_by === "airplane") return `<span class="pill warn">${esc(t("Paused: airplane mode is on"))}</span> ${btn("Resume", "resumeOsm")}`;
      const label = d.status === "error" ? t("Failed") : t("Paused");
      return `<span class="pill ${d.status === "error" ? "err" : "warn"}" title="${esc(d.error || "")}">${esc(label)}</span> ${btn("Resume", "resumeOsm")}`;
    }
    // -- Reading a country into the map data (row 1365) ------------------------------------ //
    // Two buttons, and nothing starts by itself: "Read into the map" for a file that is here, "Download and read"
    // for one that is not (the region download above, behind the one online consent, with the wish to read it noted
    // beside it). The time and the disk are shown before either is pressed, as the estimates they are. A read stops
    // on its own button and goes on from there; an unfinished first read can be removed. A read that ended before its
    // search and map were built offers to build them, with or without the file.
    let _osmReads = {}, _osmUpdating = [], _osmReadTimer = null;
    function _osmReadLive(j) { return !!j && (j.state === "running" || j.state === "queued"); }
    async function _osmLoadReads() {
      const before = [...Object.values(_osmReads).filter(_osmReadLive).map((j) => j.alpha3), ..._osmUpdating];
      const got = await api("/api/osm/reads");
      _osmReads = {};
      for (const j of got.jobs || []) _osmReads[j.alpha3] = j;
      _osmUpdating = got.updating || [];
      const live = _osmUpdating.length > 0 || Object.values(_osmReads).some(_osmReadLive);
      if (live && !_osmReadTimer) _osmReadTimer = setInterval(_osmReadTick, 2000);
      if (!live && _osmReadTimer) { clearInterval(_osmReadTimer); _osmReadTimer = null; }
      // True when a country's work has ended, whatever still runs for others: its row changed, so the page asks for the rows again.
      return before.some((a3) => !_osmReadLive(_osmReads[a3]) && !_osmUpdating.includes(a3));
    }
    async function _osmReadTick() {
      const host = $("osm-pick-state");
      if (!host || host.offsetParent === null) return;   // Settings is not on screen: ask nothing
      // Redrawn only when a figure moved, so a button under the keyboard or an open hover is not replaced every two seconds.
      const drawn = () => JSON.stringify([_osmUpdating, Object.values(_osmReads).map((j) => [j.alpha3, j.state, j.phase, j.stopping, Math.floor(j.percent || 0)])]);
      const before = drawn();
      try {
        if (await _osmLoadReads()) loadOsmPicker(); else if (drawn() !== before) _renderOsmPicker();
      } catch (e) { /* the next tick asks again; the pill keeps its last figure */ }
    }
    function _osmDuration(seconds, tf) {
      const m = Math.round(seconds / 60);
      if (m < 1) return tf("under a minute", {});
      return m < 90 ? tf("{n} min", { n: m }) : tf("{n} h", { n: Math.round(m / 6) / 10 });
    }
    function _osmReadEstimate(r, c, t, osmTf) {
      const e = r.read_estimate;
      if (!e) return `<span class="hint">${esc(t("How long it takes and how much disk it uses cannot be estimated for this country."))}</span>`;
      // What is left of it, when it goes on; the search and the map are prepared at the end, whatever was read before the stop.
      const left = _osmGoesOn(r, c) ? 1 - (c.percent_read || 0) / 100 : 1, last = e.index_seconds || 0;
      const time = _osmDuration((e.seconds - last) * left + last, osmTf);
      // A country already read holds its disk: a second read writes only what differs, and how much that is cannot be said before.
      const text = c && c.status === "complete" ? osmTf("Reading takes about {time} (estimate).", { time })
        : osmTf("Reading takes about {time} and {size} of disk (estimate).", { time, size: humanBytes(e.disk_bytes * left) });
      return `<span class="hint" title="${esc(t(e.method))}">${esc(text)}</span>`;
    }
    // An unfinished read goes on only in the file it began with; with another one, reading starts again.
    function _osmGoesOn(r, c) { return !!(c && c.unfinished && c.unfinished_bytes === r.file_bytes); }
    function _osmReadPill(r, c, j, t, osmTf) {
      if (j && j.state === "running" && j.stopping) return `<span class="pill">${esc(t("Stopping…"))}</span>`;
      const waiting = `<span class="pill">${esc(t("Waiting its turn"))}</span>`;
      if (j && (j.state === "queued" || (j.state === "running" && j.phase === "waiting"))) return waiting;
      if (j && j.state === "running") {
        const text = j.phase === "clear" ? t("Removing…")
          : j.phase === "index" ? t("Preparing the search and the map…")
          : j.percent != null ? osmTf("Reading {percent}", { percent: ooLtrIsolate(Math.floor(j.percent) + "%") }) : t("Reading…");
        const hover = j.kept ? osmTf("{n} objects kept so far", { n: fmtNum(j.kept, 0) }) : "";
        return `<span class="pill" title="${esc(hover)}">${esc(text)}</span>`;
      }
      if (_osmUpdating.includes(r.alpha3)) return `<span class="pill">${esc(t("Updating a country with the daily map files"))}</span>`;
      if (c && c.unfinished) return `<span class="pill warn">${esc(c.percent_read != null ? osmTf("Stopped at {percent}", { percent: ooLtrIsolate(Math.floor(c.percent_read) + "%") }) : t("Stopped"))}</span>`;
      if (!c) return `<span class="muted">${esc(t("Not read yet"))}</span>`;
      if (c.status === "complete") {
        // Row 286: once a daily change file was applied the extract's date is named as the extract's, never as the data's.
        const read = !c.vintage ? t("Read · the extract states no date")
          : ooOsmUpdated(c.data_date) ? osmTf("Read · extract of {date}", { date: ooIsoDate(c.vintage) })
          : osmTf("Read · data as of {date}", { date: ooIsoDate(c.vintage) });
        return `<span class="pill ok">${esc(read)}${ooOsmUpdatesHtml(c.data_date)}</span>`;
      }
      if (c.status === "ingesting") return `<span class="pill warn">${esc(t("Not finished"))}</span>`;
      return `<span class="pill err" title="${esc(c.error || "")}">${esc(t("Reading failed"))}</span>`;
    }
    function _osmReadButtons(r, c, j, t) {
      const code = esc(JSON.stringify(r.cc));
      const btn = (label, act, kind, title) => `<button class="tiny${kind || ""}"${title ? ` title="${esc(t(title))}"` : ""} ${act}>${esc(t(label))}</button>`;
      if (_osmReadLive(j)) return j.stopping ? "" : btn("Stop", `data-on-click="osmReadStop(${code}, this)"`, " secondary", j.what === "read" ? "What was read is kept; reading goes on from there." : "");
      if (_osmUpdating.includes(r.alpha3)) return "";
      if (r.read_after_download && !r.on_disk) return `<span class="hint">${esc(t("It is read when the download has finished."))}</span> ${btn("Do not read it", `data-on-click="osmReadStop(${code}, this)"`, " secondary")}`;
      const out = [];
      const unfinished = c && c.unfinished;
      const first = c && c.status !== "complete";
      // A country already read is offered again only when that would change something: another file, the other choice, objects gone.
      const same = c && !first && !unfinished && !c.missing && c.extract_bytes === r.file_bytes
        && (c.left_out || []).includes("building") === (r.buildings === false);
      if (r.on_disk && !same) out.push(btn(_osmGoesOn(r, c) ? "Continue reading" : unfinished ? "Read from the start" : c && !first ? "Read again" : "Read into the map", `data-on-click="osmReadStart(${code}, this)"`, c && !first && !unfinished ? " secondary" : ""));
      else if (!r.on_disk && r.extract && (!c || first || unfinished || c.missing)) {
        const d = _osmDlByCode()[r.extract.code];
        if (!d || d.status !== "error") out.push(btn("Download and read", `data-on-click="osmDownloadAndRead(${code}, this)"`, ""));
      }
      if (c && !unfinished && c.indexes_missing) out.push(btn("Prepare the search and the map", `data-on-click="osmReadIndexes(${code}, this)"`, "", "This country is read. Its search and its map are still to be prepared from it."));
      if (first && c.removable) out.push(btn("Remove what was read", `data-on-click="osmReadClear(${code}, this)"`, " secondary", "Removes the unfinished read of this country and frees the disk it uses."));
      return out.join(" ");
    }
    function _osmReadNotes(r, c, j, t, osmTf) {
      const out = [];
      if (j && j.state === "done" && j.sentence && !["read", "stopped", "removed"].includes(j.outcome)) out.push(t(j.sentence));
      if (c && c.missing) out.push(osmTf("{n} objects that were stored with a neighbouring country are no longer there. Read this country again to bring them back.", { n: fmtNum(c.missing, 0) }));
      const shared = (c && c.status === "complete" && c.counts && c.counts.shared) || {};
      for (const a3 of Object.keys(shared)) {
        const n = (shared[a3].n || 0) + (shared[a3].w || 0) + (shared[a3].r || []).length;
        if (n) out.push(osmTf("{n} objects on the border are stored with {country}.", { n: fmtNum(n, 0), country: _osmPickLabel(a3, a3) }));
      }
      return out.map((s) => `<div class="hint">${esc(s)}</div>`).join("");
    }
    function _osmPickLaneCell(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const c = _osmLaneByA3()[r.alpha3], j = _osmReads[r.alpha3], live = _osmReadLive(j);
      const buttons = _osmReadButtons(r, c, j, t), offers = /osmReadStart|osmDownloadAndRead/.test(buttons);
      const tick = `<label class="hint osm-read-buildings" title="${esc(t("Buildings are about half of a country's objects. Without them the map data is smaller and has no building outlines or addresses kept on buildings. The choice counts from the next read."))}">`
        + `<input type="checkbox" ${r.buildings === false ? "" : "checked"} ${live || (c && c.unfinished) ? "disabled" : ""} data-on-change="osmReadBuildings(${esc(JSON.stringify(r.cc))}, this)"> ${esc(t("Buildings"))}</label>`;
      return `<div class="osm-read-cell">${_osmReadPill(r, c, j, t, osmTf)} ${buttons} ${tick}</div>`
        + (offers ? _osmReadEstimate(r, c, t, osmTf) : "") + _osmReadNotes(r, c, j, t, osmTf);
    }
    // A refusal (409) is one of the app's own sentences, whole and translated; anything else is a failure.
    function _osmRefusal(e) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return e && e.status === 409 && typeof e.detail === "string" ? t(e.detail) : "";
    }
    async function _osmReadAct(btn, url, body) {
      if (btn) btn.disabled = true;
      try { await api(url, { method: "POST", body: JSON.stringify(body || {}) }); }
      catch (e) { toast(_osmRefusal(e) || _failMsg("Reading failed: {error}", e), "err"); }
      loadOsmPicker();
    }
    function osmReadStart(cc, btn) { return _osmReadAct(btn, `/api/osm/countries/${encodeURIComponent(cc)}/read`); }
    function osmReadIndexes(cc, btn) { return _osmReadAct(btn, `/api/osm/countries/${encodeURIComponent(cc)}/read`, { indexes_only: true }); }
    function osmReadStop(cc, btn) { return _osmReadAct(btn, `/api/osm/countries/${encodeURIComponent(cc)}/read/stop`); }
    function osmReadClear(cc, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Remove what was read of this country? The downloaded file stays."))) return;
      return _osmReadAct(btn, `/api/osm/countries/${encodeURIComponent(cc)}/read/clear`);
    }
    async function osmReadBuildings(cc, box) {
      try { await api(`/api/osm/countries/${encodeURIComponent(cc)}/buildings`, { method: "PUT", body: JSON.stringify({ buildings: !!box.checked }) }); }
      catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
      loadOsmPicker();
    }
    async function _osmFileIsHere(cc) {
      try { return ((await api("/api/osm/picker")).selected || []).some((x) => x.cc === cc && x.on_disk); }
      catch (e) { return false; }   // not known: the download is asked about, and the server does not fetch a file it has
    }
    // The consent comes first and covers the download; the wish to read is noted only once that download was taken.
    async function osmDownloadAndRead(cc, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const r = ((_osmPicker || {}).selected || []).find((x) => x.cc === cc);
      if (!r || !r.extract) return;
      const d = _osmDlByCode()[r.extract.code];
      if (btn) btn.disabled = true;
      // It ended since the page was drawn: nothing to download, so nothing to ask. Unless the file was deleted since, which the picker sees.
      const here = !!d && d.status === "done" && await _osmFileIsHere(cc);
      if (!here && (!d || !["queued", "downloading"].includes(d.status))) {
        if (!await ensureOnline(t("Download an offline map region"))) { loadOsmPicker(); return; }
        try { await api("/api/geo/downloads/start", { method: "POST", body: JSON.stringify({ code: r.extract.code }) }); }
        catch (e) { toast(_failMsg("Start failed: {error}", e), "err"); loadOsmPicker(); return; }
      }
      await _osmReadAct(btn, `/api/osm/countries/${encodeURIComponent(cc)}/read`, { after_download: true });
      _osmPoll();
    }
    function _renderOsmPicker() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const p = _osmPicker; if (!p) return;
      const host = $("osm-pick-state"), sug = $("osm-pick-suggest"), sel = $("osm-pick-add"), cad = $("osm-pick-cadence");
      const chosen = new Set((p.selected || []).map((r) => r.cc));
      if (host) {
        if (!p.enabled) {
          host.innerHTML = `<p style="margin:0"><span class="pill">${esc(t("Off"))}</span> ${esc(t(p.off || ""))}</p>`;
        } else {
          const rows = p.selected.map((r) => `<tr>
              <td><strong>${esc(_osmPickLabel(r.cc, r.name))}</strong></td>
              <td>${r.extract ? `${esc(t(r.extract.name))} · ${_osmSizeEstimate(r.extract.size_estimate_bytes)}` : `<span class="muted">—</span>`}</td>
              <td>${_osmDiffCell(r)}</td>
              <td>${_osmPickDownloadCell(r)}</td>
              <td>${_osmPickLaneCell(r)}</td>
              <td><button class="tiny secondary" data-on-click="osmPickRemove(${esc(JSON.stringify(r.cc))})">${esc(t("Remove"))}</button></td>
            </tr>`).join("");
          const shared = new Set(p.selected.filter((r) => r.extract).map((r) => r.extract.code)).size < p.selected.filter((r) => r.extract).length;
          host.innerHTML = `<div style="overflow:auto"><table class="osm-pick-table">
              <thead><tr><th>${esc(t("Country"))}</th><th>${esc(t("Continent download"))}</th><th>${esc(t("Daily changes"))}</th>
                <th>${esc(t("Download"))}</th><th>${esc(t("Map data"))}</th><th><span class="sr-only">${esc(t("Actions"))}</span></th></tr></thead>
              <tbody>${rows}</tbody></table></div>`
            + (shared ? `<div class="hint">${esc(t("Countries on the same continent share one download and one daily change file."))}</div>` : "");
        }
      }
      if (sug) {
        // R76: the country the interface language comes from is offered first, and while no
        // country is chosen, as the default first import (one button; nothing downloads until
        // it is clicked and the download itself passes the one consent). Then every other
        // country of the language and every country whose laws World law watches, each in the
        // reader's alphabetical order.
        const chip = (r, extra) => {
          const cost = r.extract ? `${t(r.extract.name)} ~${humanBytes(r.extract.size_estimate_bytes)}` : t(r.extract_reason || "");
          const title = extra ? `${cost} · ${extra}` : cost;
          return `<button class="tiny secondary" data-on-click="osmPickAddCode(${esc(JSON.stringify(r.cc))})" title="${esc(title)}">${esc(_osmPickLabel(r.cc, r.name))}${r.extract ? ` <span class="muted">· ~${humanBytes(r.extract.size_estimate_bytes)}</span>` : ""}</button>`;
        };
        const byName = (a, b) => ooCountryCompare(a.cc, b.cc);
        const open = (p.suggested || []).filter((r) => !chosen.has(r.cc))
          .sort((a, b) => (b.origin ? 1 : 0) - (a.origin ? 1 : 0) || byName(a, b));
        const law = (p.law_suggested || []).filter((r) => !chosen.has(r.cc)).sort(byName);
        let html = "";
        if (p.first && !chosen.has(p.first.cc)) {
          const f = p.first;
          const cost = f.extract ? ` <span class="muted">· ${esc(t(f.extract.name))} ~${humanBytes(f.extract.size_estimate_bytes)}</span>` : "";
          html += `<div class="osm-pick-first" style="margin-bottom:10px"><div class="hint" style="margin-bottom:4px">${esc(t(p.first_basis || ""))}</div>`
            + `<button class="tiny" data-on-click="osmPickAddCode(${esc(JSON.stringify(f.cc))})">${esc(osmTf("Start with {country}", { country: _osmPickLabel(f.cc, f.name) }))}</button>${cost}`
            + (f.extract ? "" : ` <span class="hint">${esc(t(f.extract_reason || ""))}</span>`) + `</div>`;
        }
        const floorLine = osmFloorLine(p.suggested_floor, t);
        html += open.length
          ? `<div class="hint" style="margin-bottom:4px">${esc(t(p.suggestion_basis || ""))}</div>` + open.map((r) => chip(r)).join(" ")
          : "";
        // Row 279: a language-to-country list that was not read is said, never drawn as a language with no country.
        if (floorLine) html += `<div class="hint" style="color:var(--caveat);margin-top:4px">${esc(floorLine)}</div>`;
        if (law.length) {
          html += `<div class="hint" style="margin:8px 0 4px">${esc(t(p.law_basis || ""))}</div>`
            + law.map((r) => chip(r, osmTf("{n} watched legal documents", { n: r.law_documents }))).join(" ");
        } else if (p.law_unavailable) {
          html += `<div class="hint" style="margin-top:8px">${esc(t("The countries whose laws you watch could not be read."))}</div>`;
        }
        sug.innerHTML = html;
      }
      if (sel) {
        const keep = sel.value;
        sel.innerHTML = `<option value="">${esc(t("Choose a country…"))}</option>`
          + (p.countries || []).filter((c) => !chosen.has(c.cc))
            .sort((a, b) => ooCountryCompare(a.cc, b.cc))
            .map((c) => `<option value="${esc(c.cc)}">${esc(_osmPickLabel(c.cc, c.name))}</option>`).join("");
        sel.value = keep && !chosen.has(keep) ? keep : "";
      }
      if (cad) {
        const d = p.diff || {};
        cad.textContent = `${t(d.cadence || "")} ${osmTf("Change-file estimates reviewed {date}.", { date: d.as_of || "" })}`;
      }
    }
    async function _osmPickSave(codes) {
      try {
        await api("/api/osm/countries", { method: "PUT", body: JSON.stringify({ countries: codes }) });
      } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
      loadOsmPicker();
    }
    function osmPickAddCode(cc) {
      const cur = ((_osmPicker || {}).selected || []).map((r) => r.cc);
      if (!cc || cur.includes(cc)) return;
      return _osmPickSave(cur.concat([cc]));
    }
    function osmPickAdd() {
      const sel = $("osm-pick-add");
      return osmPickAddCode(sel ? sel.value : "");
    }
    function osmPickRemove(cc) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const r = ((_osmPicker || {}).selected || []).find((x) => x.cc === cc) || {}, c = _osmLaneByA3()[r.alpha3];
      // Its Stop, Continue and Remove buttons are only in this row, so a read that is not finished is said before the row goes.
      if ((_osmReadLive(_osmReads[r.alpha3]) || (c && (c.unfinished || c.status !== "complete")))
        && !confirm(t("The read of this country is not finished. Taking the country off this list does not stop it and does not free the disk it uses; add the country again to see it. Take it off the list?"))) return;
      const cur = ((_osmPicker || {}).selected || []).map((r) => r.cc);
      return _osmPickSave(cur.filter((c) => c !== cc));
    }
    // The suggestions ARE the interface language's countries, so a language switch re-reads them
    // (and re-draws every label in the new language) rather than leaving the old language's list.
    document.addEventListener("oo:langchange", () => {
      if (_osmPicker) loadOsmPicker();
      if ($("oomap-osm-vintage") && $("oomap-osm-vintage").textContent) loadOsmVintage();
      if (_osmComp) _renderOsmCompleteness();
      if (_osmTrends) _renderOsmTrends();
      _osmGeoScope();
      _osmGeoRender();
      // Row 372(b): surfaces drawn from what they last read, redrawn here in the new language; none fetches.
      if (_wikiDumpsLast && $("dump-table") && $("dump-table").querySelector("tr")) _renderWikiDumps(_wikiDumpsLast);
      if (_osmListDrawn && !_osmStartsInFlight) _renderOsmList();
      if (_dumpIdxLast && $("dumpfts-index")) _renderDumpIndexStatus(_dumpIdxLast);
      // The per-country profile tabs and bodies, and the geography panel (its pickers, notes and map), from their caches.
      const osmProf = $("osm-profile");
      if (_osmProfileDone.length && osmProf && !osmProf.hidden && $("osm-profile-body")) {
        _renderOsmProfile();
        for (let i = 0; i < _osmProfileDone.length; i++) _osmProfileDraw(i);
      }
      const osmGeogSec = $("osm-geography");
      if (_osmGeog && osmGeogSec && !osmGeogSec.hidden) _renderOsmGeography(_osmGeogDone);
    });
    function openSettingsOsm() { showTab("settings"); (_setSubtabs || {select: showSetCat}).select("offlinemap"); }
    // "{country}, as of {date}" (the extract's date, nothing applied since) or, once a daily change file was applied,
    // "{country}: extract of {date}" followed by the last applied file's own date (row 286, R775). Returns HTML.
    function _osmVintageHead(country, vintage, dd, noDateSaid) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const head = !vintage
        ? (noDateSaid ? osmTf("{country}, date not stated in the extract", { country }) : country)
        : ooOsmUpdated(dd) ? osmTf("{country}: extract of {date}", { country, date: ooIsoDate(vintage) })
        : osmTf("{country}, as of {date}", { country, date: ooIsoDate(vintage) });
      return esc(head) + ooOsmUpdatesHtml(dd);
    }
    // Q828: the World map states the vintage of the OpenStreetMap data and links to where it
    // is chosen. Read from the lane's own record (the extract header's timestamp), never
    // assumed; a country the extract gave no date for says so.
    async function loadOsmVintage() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("oomap-osm-vintage"); if (!el) return;
      let lane = null;
      try { lane = await api("/api/osm/lane"); } catch (e) { el.textContent = ""; return; }
      const done = ((lane || {}).countries || []).filter((c) => c.status === "complete");
      const link = `<a href="#" data-on-click="openSettingsOsm();return false">${esc(t("Settings → OpenStreetMap"))}</a>`;
      el.innerHTML = done.length
        ? `${esc(t("OpenStreetMap places, roads and buildings:"))} ${done.map((c) => _osmVintageHead(_osmPickLabel(c.alpha3, c.name), c.vintage, c.data_date, true)).join(" · ")} · ${link}`
        : `${esc(t("No OpenStreetMap country has been read yet."))} ${link}`;
    }

    // -- Analytic 1: tag completeness (S05-04 S5, Q815 · 1) ------------------------------ //
    // For each country the lane read: how many of its places with metadata list each of four
    // tags. COUNTS with their n, side by side, never blended into one figure; a share only
    // where n is not zero. Per admin-1 region over row E's outlines, counted once on request
    // (local work, no network) and drawn through the ONE map, whose ranked table lists every
    // region. The caveat is visible, the method is in the hover (informed consent by layering).
    const OSM_COMP_KEYS = [
      ["opening_hours", "Opening hours"], ["website", "Website"], ["email", "E-mail address"], ["phone", "Phone number"],
    ];
    let _osmComp = null, _osmCompKey = "opening_hours", _osmCompPoll = null;
    async function loadOsmCompleteness(opts) {
      const sec = $("osm-completeness"); if (!sec) return;
      let lane = null;
      try { lane = await api("/api/osm/lane"); } catch (e) { sec.hidden = true; return; }
      const done = ((lane || {}).countries || []).filter((c) => c.status === "complete");
      if (!done.length) { sec.hidden = true; _osmComp = null; _osmGeoShow([]); loadOsmTrends([]); loadOsmProfile([]); loadOsmGeography([]); return; }
      await _osmLoadUpdates();
      const out = [];
      for (const c of done) {
        try { out.push(Object.assign({}, await api(`/api/osm/countries/${encodeURIComponent(c.alpha3)}/completeness`), { lane: c })); }
        catch (e) { out.push({ country: c.alpha3, name: c.name, status: "unreadable", lane: c }); }
      }
      _osmComp = out;
      sec.hidden = false;
      _renderOsmCompleteness();
      _osmGeoShow(done);
      if (!(opts && opts.poll)) loadOsmTrends(done);   // not awaited: the figures above must not wait on it; the 2 s count poll leaves the trends alone
      if (!(opts && opts.poll)) loadOsmProfile(done);   // likewise, and each surface is read when its tab opens
      if (!(opts && opts.poll)) loadOsmGeography(done); else _osmGeogRepaint(done);   // a finished region count reaches the map without reading the countries again
      if (_osmUpdLive()) _osmUpdSchedulePoll();
    }
    // -- The daily change files (v0.6.0 B1, the job and consent layer) ----------------------- //
    // One line under each country: how far the daily files have brought its objects, what the last
    // run said, and the button. The button goes through THE online consent (ensureOnline) and then
    // POSTs consent:true, which the route also demands. The run is a task-manager job; this line only
    // reads /api/osm/updates (local) while one is queued or running.
    let _osmUpdates = {}, _osmUpdPoll = null;
    async function _osmLoadUpdates() {
      try {
        const d = await api("/api/osm/updates");
        _osmUpdates = {};
        for (const j of (d && d.jobs) || []) _osmUpdates[j.alpha3] = j;
      } catch (e) { _osmUpdates = {}; }
    }
    // A HELD update (R768/R772) waits for "Resume the queue" in the task manager, not for this poll.
    function _osmUpdLive() { return Object.values(_osmUpdates).some((j) => (j.state === "queued" && !j.held_by) || j.state === "running"); }
    function _osmUpdInner(c) {
      const lane = c.lane;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const j = _osmUpdates[c.country];
      const live = !!j && (j.state === "queued" || j.state === "running");
      const through = (lane || {}).diff_timestamp
        ? osmCompTf("Daily change files applied through {date}.", { date: ooIsoDate(lane.diff_timestamp) })
        : t("No daily change file has been applied to this country yet.");
      let status = "";
      if (j && j.state === "queued" && j.held_by) status = t("Held: the transport changed. Resume the queue in the task manager.");
      else if (j && (j.state === "queued" || (j.state === "running" && j.phase === "waiting"))) status = t("Waiting for its turn.");
      else if (j && j.state === "running" && j.phase === "rebaselining") status = t("Cutting the country again from the downloaded extract…");
      else if (j && j.state === "running") {
        status = j.owed
          ? osmCompTf("Applying change file {done} of {n}…", { done: fmtNum(Math.min((j.applied || 0) + 1, j.owed), 0), n: fmtNum(j.owed, 0) })
          : t("Reading what the mirror holds…");
      } else if (j && j.sentence) status = t(j.sentence);
      const tip = t("Fetches this country's daily change files from download.geofabrik.de, one at a time, and applies each to this country's places only. Asks to go online first. The task manager shows the run. When the mirror no longer holds the files and the region's extract has been downloaded again, the country is cut again from that file, on this computer.");
      const btn = `<button type="button" class="tiny secondary"${live ? " disabled" : ""} title="${esc(tip)}" data-on-click="osmUpdateCountry(${esc(JSON.stringify(c.country))})">${esc(t("Update with the daily files"))}</button>`;
      return `${esc(through)} ${esc(status)} ${btn}`;
    }
    function _osmCompUpdate(c) {
      return `<div class="hint" data-osm-upd="${esc(c.country)}" style="margin-top:4px">${_osmUpdInner(c)}</div>`;
    }
    function _osmPaintUpdates() {
      for (const el of document.querySelectorAll("[data-osm-upd]")) {
        const a = el.getAttribute("data-osm-upd");
        const c = (_osmComp || []).find((x) => x.country === a);
        if (c) el.innerHTML = _osmUpdInner(c);
      }
    }
    function _osmUpdSchedulePoll() {
      if (_osmUpdPoll) return;
      _osmUpdPoll = setTimeout(async () => {
        _osmUpdPoll = null;
        const was = _osmUpdLive();
        await _osmLoadUpdates();
        _osmPaintUpdates();
        if (_osmUpdLive()) _osmUpdSchedulePoll();
        else if (was) loadOsmCompleteness();   // the run ended: the objects (and their figures) may have moved
      }, 2000);
    }
    async function osmUpdateCountry(alpha3) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!await ensureOnline(t("Update an OpenStreetMap country with the daily change files"))) return;
      try {
        await api(`/api/osm/countries/${encodeURIComponent(alpha3)}/update`, { method: "POST", body: JSON.stringify({ consent: true }) });
      } catch (e) {
        toast(_osmRefusal(e) || t("The update could not start."));
        return;
      }
      toast(t("Update queued. The task manager shows its progress."));
      await _osmLoadUpdates();
      _osmPaintUpdates();
      _osmUpdSchedulePoll();
    }
    function _osmCompShare(k) {
      return k.share == null ? "—" : `${fmtNum(k.share * 100, 1)} %`;
    }
    function _osmCompTable(keys, n) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = OSM_COMP_KEYS.map(([key, label]) => {
        const k = (keys || []).find((x) => x.key === key) || { present: 0, share: null };
        const tagTip = k.twin ? `${key} · ${k.twin}` : key;
        return `<tr><th scope="row" style="text-align:start;padding:2px 8px" title="${esc(tagTip)}">${esc(t(label))}</th>`
          + `<td style="text-align:end;padding:2px 8px">${esc(fmtNum(k.present, 0))}</td>`
          + `<td style="text-align:end;padding:2px 8px">${esc(_osmCompShare(k))}</td></tr>`;
      }).join("");
      return `<table style="margin-top:6px"><thead><tr><th scope="col" style="text-align:start;padding:2px 8px">${esc(t("Tag"))}</th>`
        + `<th scope="col" style="text-align:end;padding:2px 8px">${esc(t("Places listing it"))}</th>`
        + `<th scope="col" style="text-align:end;padding:2px 8px">${esc(osmCompTf("Share of {n}", { n: fmtNum(n, 0) }))}</th></tr></thead>`
        + `<tbody>${rows}</tbody></table>`;
    }
    function osmCompTf(s, v) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(s, v) : s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k]));
    }
    const OSM_ADMIN1_SAY = {
      "no-admin1-file": "Per region: the region outlines are not built on this install, so no region is counted.",
      "no-regions": "Per region: the region outlines hold no region of this country.",
      "not-counted": "Per region: not counted yet. Counting reads every place once, on this machine.",
      stale: "Per region: counted from an earlier read of the data or of the outlines, so the figures below are not shown.",
      interrupted: "Per region: the count stopped before it finished (the app was closed).",
      failed: "Per region: the count failed.",
      counting: "Per region: counting…",
      unreadable: "Per region: the count could not be read.",
    };
    // The element id of a country's per-region map: a stored code as an id, never on a screen.
    function _osmCompMapId(c) { return "osm-comp-map-" + c.country; }
    function _osmCompAdmin1(c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const a = c.admin1 || {};
      const btn = (label) => `<button type="button" class="tiny secondary" data-on-click="osmCountAdmin1(${esc(JSON.stringify(c.country))})">${esc(t(label))}</button>`;
      const say = OSM_ADMIN1_SAY[a.status];
      if (a.status !== "complete") {
        const again = { "not-counted": "Count per region", stale: "Count again", interrupted: "Count again", failed: "Count again" }[a.status];
        if (a.status === "counting") _osmCompSchedulePoll();
        return `<div class="hint" style="margin-top:8px">${esc(t(say || "Per region: the count could not be read."))} ${again ? btn(again) : ""}</div>`;
      }
      const lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      const keyOpts = OSM_COMP_KEYS.map(([key, label]) => `<option value="${esc(key)}"${key === _osmCompKey ? " selected" : ""}>${esc(t(label))}</option>`).join("");
      const gaps = osmCompTf("{outside} places lie in no region's outline and {nopoint} have no point of their own: counted, not placed.",
        { outside: fmtNum(a.outside || 0, 0), nopoint: fmtNum(a.no_point || 0, 0) });
      return `<div style="margin-top:10px"><label>${esc(t("Map the share of places listing"))} `
        + `<select data-osm-comp-key="${esc(c.country)}">${keyOpts}</select></label>`
        + `<div class="hint">${esc(gaps)}</div>`
        + `<div id="${esc(_osmCompMapId(c))}" style="margin-top:6px" data-lang="${esc(lang)}"></div></div>`;
    }
    function _osmCompDrawMap(c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = document.getElementById(_osmCompMapId(c)); const a = c.admin1 || {};
      if (!host || a.status !== "complete") return;
      const vals = {}, byKey = {};
      for (const r of a.regions || []) {
        const k = (r.keys || []).find((x) => x.key === _osmCompKey);
        byKey[r.key] = { r, k };
        if (k && k.share != null) vals[r.key] = k.share * 100;   // n = 0 or not counted: absent, never 0
      }
      const label = t((OSM_COMP_KEYS.find(([k]) => k === _osmCompKey) || ["", ""])[1]);
      ooMap(host, {
        regionValues: vals, unit: "%", label, aria: label,
        method: ooSaidText(a, "method"), caveat: ooSaidText(a, "caveat"),
        valueLabel: (key, v) => {
          const e = byKey[key];
          return e && e.k ? ooLtrPct(osmCompTf("{share} % ({present} of {n})", { share: fmtNum(v, 1), present: fmtNum(e.k.present, 0), n: fmtNum(e.r.n, 0) })) : ooLtrPct(`${fmtNum(v, 1)} %`);
        },
      });
    }
    // ODbL 1.0 s. 4.3: every figure below is derived from OpenStreetMap, so each OSM panel carries the credit once, compact, at its foot.
    function _osmCredit() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return `<div class="hint" data-osm-credit style="margin-top:6px">© <a class="ext-link" href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">${esc(t("OpenStreetMap contributors"))}</a> · ODbL 1.0</div>`;
    }
    function _renderOsmCompleteness() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("osm-comp-body"); if (!host || !_osmComp) return;
      host.innerHTML = _osmComp.map((c) => {
        const name = _osmPickLabel(c.country, c.name);
        const head = _osmVintageHead(name, c.vintage, c.data_date, false);   // HTML, escaped inside
        if (c.status !== "complete") {
          return `<h3 class="lib-sub">${head}</h3><div class="muted">${esc(t("This country's figures could not be read."))}</div>` + _osmCompUpdate(c);
        }
        if (!c.n) {
          return `<h3 class="lib-sub">${head}</h3><div class="muted">${esc(t("No places with metadata were kept for this country, so there is no share to show."))}</div>` + _osmCompUpdate(c);
        }
        return `<h3 class="lib-sub">${head}</h3>` + _osmCompUpdate(c)
          + `<div class="hint" title="${esc(t(c.method || ""))}">${esc(osmCompTf("{n} places with metadata, each tag counted on its own.", { n: fmtNum(c.n, 0) }))}</div>`
          + _osmCompTable(c.keys, c.n)
          + `<div class="card-caveat" style="margin-top:4px">${esc(t(c.caveat || ""))}</div>`
          + _osmCompAdmin1(c);
      }).join("");
      host.querySelectorAll("select[data-osm-comp-key]").forEach((sel) => {
        sel.addEventListener("change", () => { _osmCompKey = sel.value; _renderOsmCompleteness(); });
      });
      host.insertAdjacentHTML("beforeend", _osmCredit());
      for (const c of _osmComp) _osmCompDrawMap(c);
    }
    // -- Trends 2 and 3 (v0.6.0 B3a, S06-01 S3) ------------------------------------------- //
    // Per country the lane read: what the daily change files changed, per day -- tags gained and lost
    // (adoption), and places that appeared, disappeared or showed a closure signal. COUNTS with their
    // method (hover) and caveat (visible); the tracked window and the planet's past are two separate
    // blocks, never added; a day with no change file is absent, not a zero; and the FULL table of
    // every day sits beside each chart (the table is canonical, the chart a view of it).
    const OSM_TREND_TABS = [["adoption", "Adoption of tags over time"], ["openings", "Openings and closures"]];
    const OSM_OPEN_FIELDS = [
      ["created", "Appeared"], ["deleted", "Disappeared"], ["left_class", "Stopped qualifying"],
      ["disused", "Disused key added"], ["vacant", "Marked vacant"], ["closed", "Marked closed"],
    ];
    let _osmTrends = null, _osmTrendTab = "adoption", _osmTrendKey = "opening_hours", _osmTrendSeq = 0, _osmTrendNavs = [], _osmTrendDone = [];
    async function loadOsmTrends(done) {
      const sec = $("osm-trends"); if (!sec) return;
      const seq = ++_osmTrendSeq;   // a slower, older read must not overwrite a newer one
      _osmTrendDone = done || [];
      if (!done || !done.length) { sec.hidden = true; _osmTrends = null; return; }
      const out = [];
      for (const c of done) {
        try { out.push(Object.assign({}, await api(`/api/osm/countries/${encodeURIComponent(c.alpha3)}/trends`), { lane: c })); }
        catch (e) { out.push({ status: "unreadable", lane: c }); }
        if (seq !== _osmTrendSeq) return;
      }
      _osmTrends = out;
      sec.hidden = false;
      _renderOsmTrends();
    }
    function _osmTrendLabel(key) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return t((OSM_COMP_KEYS.find(([k]) => k === key) || ["", key])[1]);
    }
    // The openings columns a block actually measures: the planet's history has no "stopped qualifying", and no zero stands in for it.
    function _osmTrendFields(block) {
      const have = (block && block.fields) || null;
      return OSM_OPEN_FIELDS.filter(([f]) => !have || have.indexOf(f) !== -1);
    }
    function _osmTrendTable(head, rows, textCols) {
      const left = textCols || [0];   // the columns that hold words, not numbers
      const al = (i) => (left.indexOf(i) !== -1 ? "start" : "end");
      const th = head.map((h, i) => `<th scope="col" style="text-align:${al(i)};padding:2px 8px">${esc(h)}</th>`).join("");
      // A day or a month is one word: at phone width it broke at its hyphens ("2026-" over "10-02"), which reads as two numbers.
      const stay = (v) => (/^[⁦-⁩]?\d{4}-\d{2}(-\d{2})?[⁦-⁩]?$/.test(String(v)) ? ";white-space:nowrap" : "");
      const body = rows.map((r) => `<tr>${r.map((v, i) => `<${i ? "td" : "th scope=\"row\""} style="text-align:${al(i)};padding:2px 8px${stay(v)}">${esc(v)}</${i ? "td" : "th"}>`).join("")}</tr>`).join("");
      return `<div style="overflow:auto;max-height:320px;width:0;min-width:100%" data-osm-trend-scroll><table class="data"><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table></div>`;
    }
    // One block (the tracked window, or the planet's prior): the chart host, then the full table.
    function _osmTrendBlock(kind, block, monthly, idx, hostId) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const first = t(monthly ? "Month" : "Day");
      let head, rows;
      if (kind === "adoption") {
        const cols = (block.keys || []).flatMap((k) => [[k.key, "gained", "Gained"], [k.key, "lost", "Lost"]]);
        head = [first, ...cols.map(([k, , lab]) => `${_osmTrendLabel(k)} · ${t(lab)}`)];
        rows = (block.series || []).map((r) => [ooIsoDate(r.bucket), ...cols.map(([k, d]) => fmtNum((r[d] || {})[k] || 0, 0))]);
      } else {
        const fields = _osmTrendFields(block);
        head = [first, ...fields.map(([, lab]) => t(lab))];
        rows = (block.series || []).map((r) => [ooIsoDate(r.bucket), ...fields.map(([f]) => fmtNum(r[f] || 0, 0))]);
      }
      return `<div id="${hostId}" data-osm-trend-chart="${idx}" data-osm-trend-kind="${kind}" data-osm-trend-month="${monthly ? 1 : 0}"></div>`
        + `<div class="hint">${esc(osmCompTf("Sum of the counts shown: {n}. A place changed on several days or in several ways is counted each time.", { n: fmtNum(block.n || 0, 0) }))}</div>`
        + _osmTrendTable(head, rows);
    }
    function _osmTrendDrawAll() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (typeof ooChart !== "function") return;
      document.querySelectorAll("[data-osm-trend-chart]").forEach((host) => {
        const panel = host.closest ? host.closest("[data-osm-trend-panel]") : null;
        if (panel && panel.style.display === "none") return;   // drawn when its tab is shown, at a width it can measure
        const c = (_osmTrends || [])[+host.getAttribute("data-osm-trend-chart")]; if (!c) return;
        const kind = host.getAttribute("data-osm-trend-kind"), monthly = host.getAttribute("data-osm-trend-month") === "1";
        const block = monthly ? ((c.prior || {})[kind]) : c[kind]; if (!block) return;
        const at = (b) => (monthly ? `${b}-01` : b);
        let series;
        if (kind === "adoption") {
          series = [["gained", "Gained"], ["lost", "Lost"]].map(([d, lab]) => ({
            label: `${_osmTrendLabel(_osmTrendKey)} · ${t(lab)}`, unit: t("places"),
            points: (block.series || []).map((r) => ({ t: at(r.bucket), v: (r[d] || {})[_osmTrendKey] || 0 })),
          }));
        } else {
          series = _osmTrendFields(block).map(([f, lab]) => ({ label: t(lab), unit: t("places"), points: (block.series || []).map((r) => ({ t: at(r.bucket), v: r[f] || 0 })) }));
        }
        if (series[0].points.length) ooChart(host, series, { height: 200, zeroBase: true });
      });
    }
    // Where the planet's past came from: the stored monthly summary, or the history rows read on this request (and why). Stated, never implied.
    function _osmPriorSource(p) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!p || !p.available || !p.source) return "";
      const sm = p.summary || {};
      let line;
      if (p.source === "summary") {
        line = osmCompTf("Read from the monthly summary stored {built}, computed from the history file dated {vintage}.",
          { built: sm.built_at ? ooIsoDate(sm.built_at) : t("Not recorded"), vintage: p.vintage ? ooIsoDate(p.vintage) : t("Not recorded") });
      } else {
        line = t({
          "stale-cut": "Computed from the history rows on this read: the stored monthly summary is out of date (the country was cut again, or the counting rules changed).",
          "stale-rule": "Computed from the history rows on this read: the stored monthly summary is out of date (the country was cut again, or the counting rules changed).",
          "no-summary-table": "Computed from the history rows on this read: this lane has no table for the monthly summary.",
        }[sm.state] || "Computed from the history rows on this read: no monthly summary of this cut is stored yet.");
        if (sm.building) line += " " + t("A monthly summary is being built, which makes the next read faster.");
      }
      return `<div class="hint" data-osm-prior-source="${esc(p.source)}">${esc(line)}</div>`;
    }
    // A cut without a current summary asks for one, ONCE per country per session (a GET never writes, so this is a POST), then waits on the
    // cheap state read and calls back when it is current. A build that ends without one leaves the computed answer, said as such.
    const _osmPriorAsked = new Map();   // "what:alpha3" -> {surface tag -> callback}: every surface waiting on that build, once each
    // `what` names the summary: the monthly planet prior ("prior-summary", the default) or the current places ("places-summary", v0.6.0 R439).
    function _osmPriorEnsure(alpha3, p, onCurrent, tag, what) {
      if (!alpha3 || !p || !p.available || p.source !== "computed" || !p.summary) return;
      if (["not-built", "stale-cut", "stale-rule", "no-summary-table"].indexOf(p.summary.state) === -1) return;   // the build adds the table to an older lane
      const kind = what || "prior-summary", asked = `${kind}:${alpha3}`;
      if (_osmPriorAsked.has(asked)) { _osmPriorAsked.get(asked)[tag || ""] = onCurrent; return; }   // asked already: this surface is told too (a re-render replaces its own callback)
      const waiting = { [tag || ""]: onCurrent };
      _osmPriorAsked.set(asked, waiting);
      const base = `/api/osm/countries/${encodeURIComponent(alpha3)}/${kind}`;
      (async () => {
        try { await api(base, { method: "POST" }); } catch (e) { return; }
        for (let i = 0; i < 180; i++) {
          await new Promise((r) => setTimeout(r, 10000));
          let s;
          try { s = await api(base); } catch (e) { return; }
          if (s && s.state === "current") { Object.values(waiting).forEach((f) => { try { f(); } catch (e) { /* one surface's refresh must not stop the others */ } }); return; }
          if (!s || !s.building) return;
        }
      })();
    }
    // The planet's past for one kind, as its own block under the window's (or alone, when no change file was applied yet).
    function _osmTrendPrior(c, idx, kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const p = c.prior || {};
      const title = `<h4 class="lib-sub">${esc(t("The planet's past, by month (a separate source, never added to the window above)"))}</h4>`;
      if (!p.available) {
        const say = {
          "no-history-cut": "Not available: the full-history planet has not been read for this country.",
          "history-cut-unfinished": "Not available: the full-history read for this country did not finish.",
        }[p.reason] || "Not available: this lane was cut by an older build and lacks the table.";
        return title + `<div class="muted">${esc(t(say))}</div>`;
      }
      const b = p[kind] || {};
      return title + `<div class="hint" title="${esc(t(p.method || ""))}">${esc(t("Hover for the method."))}</div>` + _osmPriorSource(p)
        + _osmTrendBlock(kind, b, true, idx, `osm-trend-${idx}-prior-${kind}`)
        + `<div class="card-caveat" style="margin-top:4px">${esc(t(b.caveat || ""))}</div>`;
    }
    // The window this machine observed: how many change files, between which dates, and every stretch that was not observed.
    function _osmTrendLead(tr, live) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return live
        ? `<div class="hint">${esc(osmCompTf("Change files applied: {n}, dated {since} to {through}.", { n: fmtNum(tr.files || 0, 0), since: ooIsoDate(tr.since), through: ooIsoDate(tr.through) }))}</div>`
          + (tr.unobserved || []).map((g) => {
            const sentence = g.kind === "rebaseline"
              ? "Not observed between {from} and {to}: the mirror no longer held the change files, so the country was cut again."
              : g.kind === "hand_recut" ? "Not observed between {from} and {to}: the country was cut again by hand." : "Not observed between {from} and {to}.";
            return `<div class="hint">${esc(osmCompTf(sentence, { from: g.from_time ? ooIsoDate(g.from_time) : t("Not recorded"), to: g.to_time ? ooIsoDate(g.to_time) : t("Not recorded") }))}</div>`;
          }).join("")
        : `<div class="muted">${esc(t("No daily change file has been applied to this country yet, so there are no trends to show."))}</div>`;
    }
    function _osmTrendCountry(c, idx) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const lane = c.lane || {};
      const head = `<h3 class="lib-sub">${esc(_osmPickLabel(lane.alpha3, lane.name))}</h3>`;
      if (c.status === "unreadable" || c.status === "not-cut" || c.status === "lane-never-run") {
        return head + `<div class="muted">${esc(t("This country's trends could not be read."))}</div>`;
      }
      if (c.status !== "ok" && c.status !== "no-daily-files") return head + `<div class="muted">${esc(t("Not available: this lane was cut by an older build and lacks the table."))}</div>`;
      const live = c.status === "ok";
      const lead = _osmTrendLead(c.tracked || {}, live);
      const tabs = `<nav class="tabs" data-osm-trend-tabs>${OSM_TREND_TABS.map(([k, lab]) => `<button type="button" data-tab="${k}"${k === _osmTrendTab ? ' class="active"' : ""}>${esc(t(lab))}</button>`).join("")}</nav>`;
      const panels = OSM_TREND_TABS.map(([k]) => {
        const b = c[k] || {};
        const picker = k === "adoption"
          ? `<label class="hint">${esc(t("Show"))} <select data-osm-trend-key>${OSM_COMP_KEYS.map(([key]) => `<option value="${key}"${key === _osmTrendKey ? " selected" : ""}>${esc(_osmTrendLabel(key))}</option>`).join("")}</select></label>`
          : "";
        const window_ = live
          ? `<div class="hint" title="${esc(t(b.method || ""))}">${b.method ? esc(t("Hover for the method.")) : ""}</div>`
            + _osmTrendBlock(k, b, false, idx, `osm-trend-${idx}-${k}`)
            + `<div class="card-caveat" style="margin-top:4px">${esc(t(b.caveat || ""))}</div>`
          : "";
        return `<div data-osm-trend-panel="${k}" style="display:${k === _osmTrendTab ? "block" : "none"}">${picker}${window_}${_osmTrendPrior(c, idx, k)}</div>`;
      }).join("");
      return head + lead + tabs + panels;
    }
    function _osmTrendShowTab(key) {
      _osmTrendTab = key;
      document.querySelectorAll("[data-osm-trend-panel]").forEach((p) => { p.style.display = p.getAttribute("data-osm-trend-panel") === key ? "block" : "none"; });
      _osmTrendNavs.forEach((h) => { if (h && h.paint) h.paint(key); });   // every country's tabs agree, with no re-render (it would drop the keyboard focus)
      _osmTrendDrawAll();
    }
    function _renderOsmTrends() {
      const host = $("osm-trend-body"); if (!host || !_osmTrends) return;
      host.innerHTML = _osmTrends.map((c, i) => `<div data-osm-trend-country="${i}">${_osmTrendCountry(c, i)}</div>`).join("") + _osmCredit();
      // No `initial`: it would fire onSelect. The active button is in the markup.
      _osmTrendNavs = Array.prototype.map.call(host.querySelectorAll("[data-osm-trend-tabs]"), (nav) => ooSubtabs(nav, _osmTrendShowTab));
      host.querySelectorAll("select[data-osm-trend-key]").forEach((sel) => {
        sel.addEventListener("change", () => {
          _osmTrendKey = sel.value;
          host.querySelectorAll("select[data-osm-trend-key]").forEach((o) => { o.value = _osmTrendKey; });   // one choice, shown the same everywhere
          _osmTrendDrawAll();
        });
      });
      _osmTrendDrawAll();
      _osmTrends.forEach((c) => _osmPriorEnsure((c.lane || {}).alpha3, c.prior, () => loadOsmTrends(_osmTrendDone), "trends"));
    }
    // -- Surfaces 4 to 6 (v0.6.0 B3b, S06-01 S3) -------------------------------------------- //
    // Brands and operators, contact channels, data freshness: per country, per surface (loaded when its tab
    // opens). Three parts, from three sources, never added: what the places look like NOW (the extract with
    // every change file applied, the vintage stated), what the daily change files changed (the window this
    // machine observed), and the planet's past (a separate block). COUNTS with their method (hover) and
    // caveat (visible); the full table is beside every chart and every ranking states how many it shows of
    // how many exist.
    const OSM_PROFILE_TABS = [["brands", "Brands and operators"], ["channels", "Contact channels"], ["freshness", "Data freshness"]];
    const OSM_SOCIAL_NAMES = { facebook: "Facebook", instagram: "Instagram", twitter: "Twitter", youtube: "YouTube", tiktok: "TikTok", linkedin: "LinkedIn", telegram: "Telegram", whatsapp: "WhatsApp" };
    const OSM_AGE_LABELS = [
      ["within_1y", "Within a year"], ["y1_2", "One to two years"], ["y2_5", "Two to five years"], ["over_5y", "More than five years"], ["after", "After the vintage"],
    ];
    const OSM_FRESH_FIELDS = [["edited", "Edited"], ["checked", "Checked"]];
    const OSM_PROFILE_MAX = 2000;
    let _osmProfileDone = [], _osmProfileCache = {}, _osmProfileTab = "brands", _osmProfileKeys = { brands: "brand", channels: "facebook" };
    let _osmProfileLimit = 100, _osmProfileSeq = 0, _osmProfileNavs = [], _osmProfileFlight = {};
    async function loadOsmProfile(done) {
      const sec = $("osm-profile"); if (!sec) return;
      const seq = ++_osmProfileSeq;   // a slower, older read must not overwrite a newer one
      _osmProfileCache = {};
      _osmProfileFlight = {};
      if (!done || !done.length) { sec.hidden = true; _osmProfileDone = []; return; }
      _osmProfileDone = done;
      sec.hidden = false;
      _renderOsmProfile();
      await _osmProfileFetch(seq);
    }
    function _osmProfileCacheKey(a3, tab) { return `${a3}|${tab}|${tab === "brands" ? _osmProfileLimit : 0}`; }
    async function _osmProfileFetch(seq) {
      const tab = _osmProfileTab, flight = _osmProfileFlight;
      for (let i = 0; i < _osmProfileDone.length; i++) {
        const a3 = _osmProfileDone[i].alpha3, key = _osmProfileCacheKey(a3, tab);
        // Cached, or already being read by another loop (a tab clicked away and back): asking again would repeat the heaviest read.
        if (_osmProfileCache[key] || flight[key]) continue;
        flight[key] = true;
        let d;
        try { d = await api(`/api/osm/countries/${encodeURIComponent(a3)}/profile/${tab}?limit=${_osmProfileLimit}`); }
        catch (e) { d = { status: "unreadable" }; }
        finally { delete flight[key]; }
        if (seq !== _osmProfileSeq) return;
        _osmProfileCache[key] = d;
        if (_osmProfileCacheKey(a3, _osmProfileTab) === key) _osmProfileFill(i);   // the tab shown now is the one this read is for
        _osmPriorEnsure(a3, d.prior, () => {   // the summary is current now: forget this country's reads and read the tab shown again
          Object.keys(_osmProfileCache).forEach((k) => { if (k.indexOf(a3 + "|") === 0) delete _osmProfileCache[k]; });
          _osmProfileFetch(_osmProfileSeq);
        }, "profile");
        _osmPriorEnsure(a3, d.snapshot ? { available: true, source: d.snapshot.source, summary: d.snapshot.summary } : null, () => {   // the current places' summary is current now: read again
          Object.keys(_osmProfileCache).forEach((k) => { if (k.indexOf(a3 + "|") === 0) delete _osmProfileCache[k]; });
          _osmProfileFetch(_osmProfileSeq);
        }, "profile", "places-summary");
        if (tab !== _osmProfileTab) return;   // another tab took over; its own fetch is running
      }
    }
    function _osmProfileShare(x) { return _osmCompShare({ share: x }); }
    function _osmProfileLabel(key) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (OSM_SOCIAL_NAMES[key]) return OSM_SOCIAL_NAMES[key];   // a service's own name, never translated
      const known = OSM_COMP_KEYS.find(([k]) => k === key);
      if (known) return t(known[1]);
      return key === "social" ? t("Social") : key;               // a tag key (brand, operator:wikidata ...) is shown as the tag
    }
    function _osmProfileSnapBrands(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      const head = [t("Tag"), t("Places"), osmCompTf("Share of {n}", { n: fmtNum(s.n || 0, 0) })];
      const tags = _osmTrendTable(head, (s.tags || []).map((x) => [x.key, fmtNum(x.present, 0), _osmProfileShare(x.share)]));
      const ranks = (s.rankings || []).map((r) => {
        const title = r.key === "brand" ? t("Brands, by number of places") : t("Brand identifiers (brand:wikidata), by number of places");
        const col = r.key === "brand" ? t("Brand") : t("Identifier");
        const more = (r.shown < r.total && (s.limit || 0) < OSM_PROFILE_MAX)
          ? ` <button type="button" class="btn" data-osm-profile-more>${esc(t("Show more"))}</button>` : "";
        return `<h4 class="lib-sub">${esc(title)}</h4>`
          + `<div class="hint">${esc(osmCompTf("{shown} of {total} shown.", { shown: fmtNum(r.shown, 0), total: fmtNum(r.total, 0) }))}${more}</div>`
          + _osmTrendTable([t("Rank"), col, t("Places")], (r.rows || []).map((x, j) => [fmtNum(j + 1, 0), x.value, fmtNum(x.places, 0)]), [0, 1]);
      }).join("");
      return tags + ranks;
    }
    function _osmProfileSnapChannels(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      const share = osmCompTf("Share of {n}", { n: fmtNum(s.n || 0, 0) });
      const chan = _osmTrendTable([t("Channel"), t("Places"), share], (s.channels || []).map((x) => [_osmProfileLabel(x.key), fmtNum(x.present, 0), _osmProfileShare(x.share)]));
      const social = `<h4 class="lib-sub">${esc(t("Social services"))}</h4>`
        + _osmTrendTable([t("Service"), t("Places"), share], (s.social || []).map((x) => [_osmProfileLabel(x.key), fmtNum(x.present, 0), _osmProfileShare(x.share)]));
      const mix = `<h4 class="lib-sub">${esc(t("Places by number of channels carried"))}</h4>`
        + _osmTrendTable([t("Channels carried"), t("Places"), share], (s.mix || []).map((x) => [fmtNum(x.channels, 0), fmtNum(x.places, 0), _osmProfileShare(x.share)]));
      return chan + social + mix;
    }
    function _osmProfileSnapFreshness(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      const share = osmCompTf("Share of {n}", { n: fmtNum(s.n || 0, 0) });
      const le = s.last_edit || {}, cd = s.check_date || {};
      const gone = (le.reason || cd.reason) === "date-not-read"
        ? t("Not available: daily change files were applied and their data date was not read, so there is no date to measure the ages from.")
        : t("Not available: neither the extract nor a change file states a date to measure the ages from.");
      let out = `<h4 class="lib-sub">${esc(t("Last edited, counted back from the vintage"))}</h4>`;
      if (le.available === false) out += `<div class="muted">${esc(gone)}</div>`;
      else {
        const rows = OSM_AGE_LABELS.map(([k, lab]) => {
          const b = (le.buckets || []).find((x) => x.bucket === k) || { places: 0, share: null };
          return [t(lab), fmtNum(b.places, 0), _osmProfileShare(b.share)];
        });
        rows.push([t("No timestamp"), fmtNum(le.no_timestamp || 0, 0), _osmProfileShare(s.n ? (le.no_timestamp || 0) / s.n : null)]);
        out += _osmTrendTable([t("Last edited"), t("Places"), share], rows);
      }
      out += `<h4 class="lib-sub">${esc(t("Carrying a check_date"))}</h4>`
        + `<div class="hint">${esc(osmCompTf("{present} of {n} places carry a check_date ({share}).", { present: fmtNum(cd.present || 0, 0), n: fmtNum(s.n || 0, 0), share: _osmProfileShare(cd.share) }))}</div>`;
      if (cd.available === false) return out + `<div class="muted">${esc(gone)}</div>`;
      const rows = OSM_AGE_LABELS.map(([k, lab]) => {
        const b = (cd.buckets || []).find((x) => x.bucket === k) || { places: 0, share: null };
        return [t(lab), fmtNum(b.places, 0), _osmProfileShare(b.share)];
      });
      rows.push([t("Not a date"), fmtNum(cd.unreadable || 0, 0), _osmProfileShare(s.n ? (cd.unreadable || 0) / s.n : null)]);
      return out + _osmTrendTable([t("check_date aged"), t("Places"), share], rows);
    }
    // One block of per-day (or per-month) series: the chart host, then the full table.
    function _osmProfileBlock(tab, block, monthly, idx, hostId) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const first = t(monthly ? "Month" : "Day");
      let head, rows;
      if (tab === "freshness") {
        head = [first, ...OSM_FRESH_FIELDS.map(([, lab]) => t(lab))];
        rows = (block.series || []).map((r) => [ooIsoDate(r.bucket), ...OSM_FRESH_FIELDS.map(([f]) => fmtNum(r[f] || 0, 0))]);
      } else {
        const cols = (block.keys || []).flatMap((k) => [[k.key, "gained", "Gained"], [k.key, "lost", "Lost"]]);
        head = [first, ...cols.map(([k, , lab]) => `${_osmProfileLabel(k)} · ${t(lab)}`)];
        rows = (block.series || []).map((r) => [ooIsoDate(r.bucket), ...cols.map(([k, d]) => fmtNum((r[d] || {})[k] || 0, 0))]);
      }
      return `<div id="${hostId}" data-osm-profile-chart="${idx}" data-osm-profile-month="${monthly ? 1 : 0}"></div>`
        + `<div class="hint">${esc(osmCompTf("Sum of the counts shown: {n}. A place changed on several days or in several ways is counted each time.", { n: fmtNum(block.n || 0, 0) }))}</div>`
        + _osmTrendTable(head, rows);
    }
    function _osmProfilePicker(tab, block) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (tab === "freshness" || !(block.keys || []).length) return "";
      const cur = _osmProfileKeys[tab];
      return `<label class="hint">${esc(t("Show"))} <select data-osm-profile-key>${block.keys.map((k) => `<option value="${esc(k.key)}"${k.key === cur ? " selected" : ""}>${esc(_osmProfileLabel(k.key))}</option>`).join("")}</select></label>`;
    }
    function _osmProfileBody(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const lane = _osmProfileDone[i] || {}, tab = _osmProfileTab;
      const d = _osmProfileCache[_osmProfileCacheKey(lane.alpha3, tab)];
      if (!d) return `<div class="muted">${esc(t("Loading…"))}</div>`;
      if (d.status !== "ok") return `<div class="muted">${esc(t("This country's trends could not be read."))}</div>`;
      const v = d.vintage || {}, snap = d.snapshot || {};
      const extract = v.extract ? ooIsoDate(v.extract) : t("Not recorded");
      const vint = v.last_diff
        ? osmCompTf("Counted from the extract of {extract}, with change files applied through {through}.", { extract, through: ooIsoDate(v.last_diff) })
        : v.updates === "date_not_read" ? osmCompTf("Counted from the extract of {extract}, with daily updates applied; their data date was not read.", { extract })
        : osmCompTf("Counted from the extract of {extract}; no change file has been applied since.", { extract });
      const now = `<h4 class="lib-sub">${esc(t("Counted now"))}</h4>`
        + `<div class="hint" title="${esc(t(snap.method || ""))}">${esc(vint)} ${esc(t("Hover for the method."))}</div>`
        + (tab === "brands" ? _osmProfileSnapBrands(snap) : tab === "channels" ? _osmProfileSnapChannels(snap) : _osmProfileSnapFreshness(snap))
        + `<div class="card-caveat" style="margin-top:4px">${esc(t(snap.caveat || ""))}</div>`;
      const ch = d.changes || {};
      let changes = `<h4 class="lib-sub">${esc(t("What the daily change files changed"))}</h4>`;
      if (ch.status === "ok") {
        changes += _osmTrendLead(ch.tracked || {}, true) + _osmProfilePicker(tab, ch)
          + `<div class="hint" title="${esc(t(ch.method || ""))}">${esc(t("Hover for the method."))}</div>`
          + _osmProfileBlock(tab, ch, false, i, `osm-profile-${i}-changes`)
          + `<div class="card-caveat" style="margin-top:4px">${esc(t(ch.caveat || ""))}</div>`;
      } else if (ch.status === "no-daily-files") {
        changes += `<div class="muted">${esc(t("No daily change file has been applied to this country yet, so there are no trends to show."))}</div>`;
      } else {
        changes += `<div class="muted">${esc(t("Not available: this lane was cut by an older build and lacks the table."))}</div>`;
      }
      const p = d.prior || {};
      let prior = `<h4 class="lib-sub">${esc(t("The planet's past, by month (a separate source, never added to the window above)"))}</h4>`;
      if (!p.available) {
        const say = {
          "no-history-cut": "Not available: the full-history planet has not been read for this country.",
          "history-cut-unfinished": "Not available: the full-history read for this country did not finish.",
        }[p.reason] || "Not available: this lane was cut by an older build and lacks the table.";
        prior += `<div class="muted">${esc(t(say))}</div>`;
      } else {
        prior += `<div class="hint" title="${esc(t(p.method || ""))}">${esc(t("Hover for the method."))}</div>` + _osmPriorSource(p)
          + _osmProfileBlock(tab, p, true, i, `osm-profile-${i}-prior`)
          + `<div class="card-caveat" style="margin-top:4px">${esc(t(p.caveat || ""))}</div>`;
      }
      return now + changes + prior;
    }
    function _osmProfileDraw(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (typeof ooChart !== "function") return;
      const tab = _osmProfileTab;
      const d = _osmProfileCache[_osmProfileCacheKey((_osmProfileDone[i] || {}).alpha3, tab)]; if (!d) return;
      document.querySelectorAll(`[data-osm-profile-chart="${i}"]`).forEach((host) => {
        const monthly = host.getAttribute("data-osm-profile-month") === "1";
        const block = monthly ? d.prior : d.changes; if (!block || !block.series) return;
        const at = (b) => (monthly ? `${b}-01` : b);
        const key = _osmProfileKeys[tab];
        const series = tab === "freshness"
          ? OSM_FRESH_FIELDS.map(([f, lab]) => ({ label: t(lab), unit: t("places"), points: block.series.map((r) => ({ t: at(r.bucket), v: r[f] || 0 })) }))
          : [["gained", "Gained"], ["lost", "Lost"]].map(([dir, lab]) => ({
            label: `${_osmProfileLabel(key)} · ${t(lab)}`, unit: t("places"),
            points: block.series.map((r) => ({ t: at(r.bucket), v: (r[dir] || {})[key] || 0 })),
          }));
        if (series[0].points.length) ooChart(host, series, { height: 200, zeroBase: true });
      });
    }
    function _osmProfileFill(i) {
      const host = document.querySelector(`[data-osm-profile-body="${i}"]`); if (!host) return;
      host.innerHTML = _osmProfileBody(i);
      _osmProfileDraw(i);
    }
    function _osmProfileShowTab(key) {
      _osmProfileTab = key;
      _osmProfileNavs.forEach((h) => { if (h && h.paint) h.paint(key); });   // every country's tabs agree, with no re-render (it would drop the keyboard focus)
      for (let i = 0; i < _osmProfileDone.length; i++) _osmProfileFill(i);
      _osmProfileFetch(_osmProfileSeq);
    }
    function _renderOsmProfile() {
      const host = $("osm-profile-body"); if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      host.innerHTML = _osmProfileDone.map((lane, i) => {
        const tabs = `<nav class="tabs" data-osm-profile-tabs>${OSM_PROFILE_TABS.map(([k, lab]) => `<button type="button" data-tab="${k}"${k === _osmProfileTab ? ' class="active"' : ""}>${esc(t(lab))}</button>`).join("")}</nav>`;
        return `<div data-osm-profile-country="${i}"><h3 class="lib-sub">${esc(_osmPickLabel(lane.alpha3, lane.name))}</h3>${tabs}<div data-osm-profile-body="${i}">${_osmProfileBody(i)}</div></div>`;
      }).join("") + _osmCredit();
      // No `initial`: it would fire onSelect. The active button is in the markup.
      _osmProfileNavs = Array.prototype.map.call(host.querySelectorAll("[data-osm-profile-tabs]"), (nav) => ooSubtabs(nav, _osmProfileShowTab));
      if (host.getAttribute("data-bound") === "1") return;
      host.setAttribute("data-bound", "1");
      // One listener for the host: the bodies are rewritten as their reads arrive, so none is bound to an element inside them.
      host.addEventListener("change", (ev) => {
        const sel = ev.target && ev.target.closest ? ev.target.closest("select[data-osm-profile-key]") : null; if (!sel) return;
        _osmProfileKeys[_osmProfileTab] = sel.value;
        host.querySelectorAll("select[data-osm-profile-key]").forEach((o) => { o.value = sel.value; });   // one choice, shown the same everywhere
        for (let i = 0; i < _osmProfileDone.length; i++) _osmProfileDraw(i);
      });
      host.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("button[data-osm-profile-more]") : null; if (!btn) return;
        _osmProfileLimit = Math.min(_osmProfileLimit * 4, OSM_PROFILE_MAX);
        for (let i = 0; i < _osmProfileDone.length; i++) _osmProfileFill(i);
        _osmProfileFetch(_osmProfileSeq);
      });
    }
    function _osmCompSchedulePoll() {
      if (_osmCompPoll) return;
      _osmCompPoll = setTimeout(async () => { _osmCompPoll = null; await loadOsmCompleteness({ poll: true }); }, 2000);
    }
    async function osmCountAdmin1(alpha3) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        await api(`/api/osm/countries/${encodeURIComponent(alpha3)}/admin1`, { method: "POST" });
      } catch (e) {
        toast(t("The count per region could not start."));
      }
      loadOsmCompleteness();
    }

    // -- The geography axis (v0.6.0 B3c, S06-01 S4, Q816 = a) ----------------------------------- //
    // One choropleth over the ONE map component (ooMap, Equal Earth through project(lon, lat)): by country, or by the
    // admin-1 regions of one country. The colour is a COUNT of places (or the share of the area's own places, offered
    // beside it because a large area is darker only for being large); the ranked table ooMap draws beside the map holds
    // every value, uncapped, and the map is a picture of it. No score, no threshold, no coverage bar. Each map states its
    // vintage: the extract's date and the newest daily change file applied, per country. An area with no figure (a measure
    // that needs a date the country does not state, a window nobody observed, a split counted before the measure existed)
    // is hatched as «no data» by ooMap and explained below the map -- never drawn as zero.
    const OSM_GEOG_MEASURES = [
      ["places", "Places with metadata"], ["brand", "Places carrying a brand tag"], ["checked", "Places carrying a check_date"],
      ["edited_1y", "Places last edited within a year of the vintage"], ["changed", "Places with a tag changed in the window observed here"],
    ];
    let _osmGeog = null, _osmGeogLevel = "countries", _osmGeogMeasure = "places", _osmGeogForm = "count", _osmGeogSeq = 0;
    async function loadOsmGeography(done) {
      const sec = $("osm-geography"); if (!sec) return;
      const seq = ++_osmGeogSeq;   // a slower, older read must not overwrite a newer one
      if (!done || !done.length) { sec.hidden = true; _osmGeog = null; return; }
      sec.hidden = false;
      let d;
      try { d = await api("/api/osm/geography"); } catch (e) { d = { status: "unreadable" }; }
      if (seq !== _osmGeogSeq) return;
      _osmGeog = d;
      _renderOsmGeography(done);
      // Each country whose figures were computed on this read asks for its stored summary once; the view is read again when it is current.
      // Builds finish one country at a time and a read computes every country still unbuilt, so the reads are coalesced into one.
      ((d && d.areas) || []).forEach((a) => _osmPriorEnsure(a.alpha3, a.places_summary ? { available: true, source: a.places_summary.source, summary: a.places_summary } : null,
        () => _osmGeogReloadSoon(done), "geography", "places-summary"));
    }
    let _osmGeogReloadTimer = null;
    function _osmGeogReloadSoon(done) {
      if (_osmGeogReloadTimer) return;   // one read already waits: it will see every build that finished before it
      _osmGeogReloadTimer = setTimeout(() => { _osmGeogReloadTimer = null; loadOsmGeography(done); }, 4000);
    }
    // The 2 s count poll: redraw the figures only when the level in view has something new (a region count finishing), and leave the
    // controls alone, so an open dropdown is not closed under the reader and the map is not rebuilt on every tick.
    let _osmGeogSig = "", _osmGeogShellSig = "";
    function _osmGeogShellOf(done) { return JSON.stringify((done || []).map((c) => [c.alpha3, c.vintage, c.diff_timestamp])); }
    function _osmGeogSigOf() {
      if (_osmGeogLevel === "countries") return "countries";
      const c = (_osmComp || []).find((x) => x.country === _osmGeogLevel);
      return JSON.stringify(c && c.admin1 ? [c.admin1.status, c.admin1.regions] : null);
    }
    function _osmGeogRepaint(done) {
      if (!_osmGeog || !document.querySelector("[data-osm-geog-out]")) return;
      // the countries held, or a vintage, changed: the level picker and the vintage lines need the whole panel, not only the figures
      if (_osmGeogShellOf(done) !== _osmGeogShellSig) { _renderOsmGeography(done); return; }
      const sig = _osmGeogSigOf(); if (sig === _osmGeogSig) return;
      _osmGeogDone = done; _osmGeogDraw(done);
    }
    function _osmGeogVintage(name, v, since) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const extract = v && v.extract ? ooIsoDate(v.extract) : t("Not recorded");
      const sentence = v && v.last_diff
        ? osmCompTf("Counted from the extract of {extract}, with change files applied through {through}.", { extract, through: ooIsoDate(v.last_diff) })
        : v && v.updates === "date_not_read" ? osmCompTf("Counted from the extract of {extract}, with daily updates applied; their data date was not read.", { extract })
        : osmCompTf("Counted from the extract of {extract}; no change file has been applied since.", { extract });
      // The «changed» measure counts a window, so it says where the window starts (Q814 = b: observed here, never the planet's past).
      const window_ = since ? " " + osmCompTf("Changes observed here since {since}.", { since: ooIsoDate(since) }) : "";
      return `${name}: ${sentence}${window_}`;
    }
    function _osmGeogShare(raw, n) { return n > 0 ? `${fmtNum(raw / n * 100, 1)} %` : "—"; }
    // The figures of the level in view: {rows: [{key, name, raw, n}], absent: [{name, why}], vintage: [sentence], note}.
    function _osmGeogFigures(done) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const m = _osmGeogMeasure, out = { rows: [], absent: [], vintage: [], note: "" };
      if (_osmGeogLevel === "countries") {
        for (const a of (_osmGeog.areas || [])) {
          const name = _osmPickLabel(a.alpha3, a.name);
          out.vintage.push(_osmGeogVintage(name, a.vintage, m === "changed" ? a.observed_since : null));
          const raw = (a.values || {})[m];
          if (raw == null) out.absent.push({ name, why: (a.reasons || {})[m] || "" });
          else out.rows.push({ key: (a.alpha2 || "").toLowerCase(), name, raw, n: a.n });
        }
        if ((_osmGeog.not_cut || []).length) out.note = osmCompTf("Not drawn, because their cut did not finish: {names}.", { names: _osmGeog.not_cut.join(", ") });
        return out;
      }
      const c = (_osmComp || []).find((x) => x.country === _osmGeogLevel);
      const lane = (done || []).find((x) => x.alpha3 === _osmGeogLevel);
      if (!c || !lane) return out;
      const cname = _osmPickLabel(lane.alpha3, lane.name);
      out.vintage.push(_osmGeogVintage(cname, lane.data_date || { extract: lane.vintage, last_diff: lane.diff_timestamp }));
      const a = c.admin1 || {};
      if (m === "changed") { out.note = t("A change row records the country a place was in, not its region, so this measure is drawn by country only."); return out; }
      if (a.status !== "complete") { out.status = a.status || "unreadable"; return out; }
      for (const r of a.regions || []) {
        const name = _osmAdmin1Label(r);
        const raw = r.n == null ? null : (m === "places" ? r.n : (r.measures ? r.measures[m] : null));
        if (raw == null) out.absent.push({ name, why: r.n != null && !r.measures ? "recount" : (r.measures ? ((lane.data_date || {}).updates === "date_not_read" ? "date-not-read" : "no-reference") : "") });
        else out.rows.push({ key: r.key, name, raw, n: r.n });
      }
      return out;
    }
    function _osmAdmin1Label(r) {
      const lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      return (r.names && r.names[lang]) || r.name || r.key;
    }
    async function _osmGeogDraw(done) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = document.querySelector("[data-osm-geog-out]"); if (!out || !_osmGeog) return;
      _osmGeogSig = _osmGeogSigOf();
      const m = _osmGeogMeasure, share = _osmGeogForm === "share" && m !== "places";
      const f = _osmGeogFigures(done);
      const lab = t((OSM_GEOG_MEASURES.find(([k]) => k === m) || ["", ""])[1]);
      const label = share ? `${lab} · ${t("Share of the area's places")}` : lab;
      const vintage = f.vintage.map((v) => `<div class="hint" data-osm-geog-vintage>${esc(v)}</div>`).join("");
      let notes = "";
      if (f.status) {
        const again = { "not-counted": "Count per region", stale: "Count again", interrupted: "Count again", failed: "Count again" }[f.status];
        const btn = again ? ` <button type="button" class="tiny secondary" data-on-click="osmCountAdmin1(${esc(JSON.stringify(_osmGeogLevel))})">${esc(t(again))}</button>` : "";
        notes += `<div class="hint">${esc(t(OSM_ADMIN1_SAY[f.status] || OSM_ADMIN1_SAY.unreadable))}${btn}</div>`;
      }
      if (f.note) notes += `<div class="hint">${esc(f.note)}</div>`;
      const why = { "no-reference": "Not available: neither the extract nor a change file states a date to measure the ages from.",
        "date-not-read": "Not available: daily change files were applied and their data date was not read, so there is no date to measure the ages from.",
        "no-daily-files": "No daily change file has been applied to this country yet.", "old-lane": "Could not be read",
        recount: "Counted before this measure existed: count the regions again to add it.",
        "no-places": "No places were counted here, so there is no share." };
      const detail = {}, values = {};
      for (const r of f.rows) {
        const v = share ? (r.n > 0 ? r.raw / r.n * 100 : null) : r.raw;
        if (v == null) { f.absent.push({ name: r.name, why: "no-places" }); continue; }   // a share of no places is no figure, not 0 %
        values[r.key] = v;
        detail[r.key] = r;
      }
      const lines = f.absent.map((x) => `${x.name}: ${t(why[x.why] || "Not recorded")}`);
      if (lines.length) notes += `<div class="hint" data-osm-geog-absent>${lines.map(esc).join("<br>")}</div>`;
      out.innerHTML = `${vintage}${notes}<div data-osm-geog-map style="margin-top:6px"></div>`
        + `<div class="card-caveat" style="margin-top:4px">${esc(t(_osmGeog.caveat || ""))}</div>`;
      const host = out.querySelector("[data-osm-geog-map]");
      if (f.status || (_osmGeogLevel !== "countries" && m === "changed") || !Object.keys(values).length) return;
      const valueLabel = (key, v) => {
        const r = detail[key]; if (!r) return `${fmtNum(v, 1)}`;
        return m === "places" ? `${fmtNum(r.raw, 0)} ${t("places")}`
          : osmCompTf("{count} of {n} places ({share})", { count: fmtNum(r.raw, 0), n: fmtNum(r.n, 0), share: _osmGeogShare(r.raw, r.n) });
      };
      const common = { unit: share ? "%" : "", label, aria: label, method: ooSaidText(_osmGeog, "method"), valueLabel };   // the caveat is the panel's own line above: said once, whether or not a map is drawn
      if (_osmGeogLevel === "countries") await ooMap(host, Object.assign({ values }, common));
      else await ooMap(host, Object.assign({ regionValues: values }, common));
    }
    function _renderOsmGeography(done) {
      const host = $("osm-geography-body"); if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!_osmGeog || _osmGeog.status !== "ok") {
        host.innerHTML = `<div class="muted">${esc(t("OpenStreetMap: the view could not be read."))}</div>`;
        return;
      }
      if (_osmGeogLevel !== "countries" && !(done || []).some((c) => c.alpha3 === _osmGeogLevel)) _osmGeogLevel = "countries";
      const levelOpts = [`<option value="countries"${_osmGeogLevel === "countries" ? " selected" : ""}>${esc(t("Countries"))}</option>`]
        .concat((done || []).map((c) => `<option value="${esc(c.alpha3)}"${_osmGeogLevel === c.alpha3 ? " selected" : ""}>${esc(osmCompTf("Regions of {country}", { country: _osmPickLabel(c.alpha3, c.name) }))}</option>`)).join("");
      const measureOpts = OSM_GEOG_MEASURES.map(([k, lab]) => `<option value="${k}"${k === _osmGeogMeasure ? " selected" : ""}>${esc(t(lab))}</option>`).join("");
      const formOpts = [["count", "Number of places"], ["share", "Share of the area's places"]]
        .map(([k, lab]) => `<option value="${k}"${k === _osmGeogForm ? " selected" : ""}>${esc(t(lab))}</option>`).join("");
      host.innerHTML = `<div class="hint" title="${esc(t(_osmGeog.method || ""))}">${esc(t("The colour is the number in the ranked table beside the map. Nothing is capped and nothing is scored."))}</div>`
        + `<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:6px">`
        + `<label>${esc(t("Map by"))} <select data-osm-geog="level">${levelOpts}</select></label>`
        + `<label>${esc(t("Measure"))} <select data-osm-geog="measure">${measureOpts}</select></label>`
        + `<label>${esc(t("Show"))} <select data-osm-geog="form"${_osmGeogMeasure === "places" ? " disabled" : ""}>${formOpts}</select></label></div>`
        + `<div data-osm-geog-out></div>` + _osmCredit();
      if (host.getAttribute("data-bound") !== "1") {
        host.setAttribute("data-bound", "1");
        // One listener for the host: the controls are rewritten with each render, so none is bound to an element inside it.
        host.addEventListener("change", (ev) => {
          const sel = ev.target && ev.target.closest ? ev.target.closest("select[data-osm-geog]") : null; if (!sel) return;
          const which = sel.getAttribute("data-osm-geog");
          if (which === "level") _osmGeogLevel = sel.value;
          else if (which === "measure") _osmGeogMeasure = sel.value;
          else _osmGeogForm = sel.value;
          const form = host.querySelector('select[data-osm-geog="form"]');
          if (form) form.disabled = _osmGeogMeasure === "places";   // the share of «all the places» is always 100 %
          _osmGeogDraw(_osmGeogDone);
        });
      }
      _osmGeogDone = done;
      _osmGeogShellSig = _osmGeogShellOf(done);
      _osmGeogDraw(done);
    }
    let _osmGeogDone = [];

    // -- The local geocoder (S05-04 S5, Q820) --------------------------------------------- //
    // Over the addresses of the OSM countries read, nothing else: every word typed must be in
    // one address, the house number included, so a near miss is "not located", never the
    // nearest spelling. The scope sentence Q820 requires is shown beside the box, always.
    let _osmGeoCountries = [];
    function _osmGeoShow(done) {
      const sec = $("osm-geocoder"); if (!sec) return;
      _osmGeoCountries = done || [];
      sec.hidden = !_osmGeoCountries.length;
      _osmGeoScope();
      const form = $("osm-geo-form");
      if (form && !form._wired) {
        form._wired = true;
        form.addEventListener("submit", (ev) => { ev.preventDefault(); osmLocate(); });
      }
    }
    function _osmGeoScope() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("osm-geo-scope"); if (!el) return;
      const names = _osmGeoCountries.map((c) => _osmPickLabel(c.alpha3, c.name)).join(", ");
      el.textContent = `${osmCompTf("Searched: the addresses OpenStreetMap records in {countries}.", { countries: names })} ${t("Addresses outside your OpenStreetMap countries are not located.")}`;
    }
    // The last answer is kept so a language switch re-draws it in the new language rather than
    // leaving the old language's sentence under a re-labelled box.
    let _osmGeoLast = null, _osmGeoSeq = 0;
    async function osmLocate() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("osm-geo-out"); const q = ($("osm-geo-q") || {}).value || "";
      if (!out || !q.trim()) return;
      const my = ++_osmGeoSeq;
      out.innerHTML = `<div class="muted">${esc(t("Loading…"))}</div>`;
      let d;
      try { d = await api("/api/osm/geocode?" + new URLSearchParams({ q: q.trim() }).toString()); }
      catch (e) { d = { failed: true }; }
      if (my !== _osmGeoSeq) return;                 // a newer question was asked meanwhile
      _osmGeoLast = d;
      _osmGeoRender();
    }
    function _osmGeoRender() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("osm-geo-out"), d = _osmGeoLast;
      if (!out || !d) return;
      if (d.failed) { out.innerHTML = `<div style="color:var(--err)">${esc(t("The address could not be looked up here."))}</div>`; return; }
      if (d.status === "no-country") {
        out.innerHTML = `<div class="muted">${esc(t("No OpenStreetMap country's addresses are indexed on this machine yet."))}</div>`;
        return;
      }
      if (d.status === "empty") {
        out.innerHTML = `<div class="hint">${esc(t("Type a house number, street, postcode or town."))}</div>`;
        return;
      }
      if (!d.results.length) {
        out.innerHTML = `<div class="hint">${esc(t("Not located: no address in your OpenStreetMap countries holds every word typed. Nothing nearby is offered in its place."))}</div>`;
        return;
      }
      const rows = d.results.map((r) => `<tr><td dir="auto">${esc(r.address)}</td>`
        + `<td style="text-align:end;padding:2px 8px">${esc(`${(+r.lat).toFixed(5)}, ${(+r.lon).toFixed(5)}`)}</td>`
        + `<td><button type="button" class="tiny secondary" data-on-click="openOsmObjectCard(${esc(JSON.stringify(r.object))})">${esc(t("Open"))}</button></td></tr>`).join("");
      const more = d.total > d.results.length ? `<div class="hint">${esc(osmCompTf("{shown} of {total} addresses shown.", { shown: fmtNum(d.results.length, 0), total: fmtNum(d.total, 0) }))}</div>` : "";
      out.innerHTML = `<table class="data" title="${esc(t(d.method || ""))}"><tbody>${rows}</tbody></table>${more}`;
    }

    // -- The full-history planet (S05-04 S4, Q814 = b) -------------------------------- //
    // One planet-wide file, far larger than any continent, so its EXACT size is read from the
    // mirror before the Download button exists (a sized download, shown before it starts). The
    // size read is itself a network action and passes the one online consent (invariant #14e:
    // the gate covers what helps you decide); a refusal by the kill switch is named as such.
    let _osmHistory = null, _osmHistorySize = null;
    async function loadOsmHistory() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("osm-hist-body"); if (!host) return;
      try { _osmHistory = await api("/api/osm/history"); _renderOsmHistory(); }
      catch (e) { host.innerHTML = `<div class="muted">${esc(t("Could not load the full history's state."))}</div>`; }
    }
    function _osmHistSizeLine() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const r = _osmHistorySize; if (!r) return "";
      if (r.size_bytes == null) {
        const why = { airplane: "The size could not be read: airplane mode is on.",
          unreachable: "The size could not be read: the mirror did not answer.",
          "no-content-length": "The size could not be read: the mirror did not state it." }[r.reason] || "The size could not be read: the mirror did not answer.";
        return `<div class="hint">${esc(t(why))}</div>`;
      }
      const free = r.free_bytes == null ? t("unknown") : humanBytes(r.free_bytes);
      let out = `<div class="hint">${esc(osmTf("Exact size on the mirror: {size}. Free space here: {free}.", { size: humanBytes(r.size_bytes), free }))}</div>`;
      if (r.free_bytes != null && r.free_bytes < r.size_bytes) out += `<div class="hint" style="color:var(--caveat)">${esc(t("Not enough free space here for this file."))}</div>`;
      return out;
    }
    function _osmHistDownloadCell(code) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const d = _osmDlByCode()[code], c = esc(JSON.stringify(code));
      if (!d) {
        const read = `<button class="tiny secondary" data-on-click="osmHistoryReadSize(this)">${esc(t("Read the exact size"))}</button>`;
        const r = _osmHistorySize;
        if (!r || r.size_bytes == null) return `${read} <span class="muted">${esc(t("The download starts only once its exact size is shown."))}</span>`;
        return `${read} <button class="tiny danger" data-on-click="osmHistoryDownload(this)">${esc(osmTf("Download ({size})", { size: humanBytes(r.size_bytes) }))}</button>`;
      }
      if (d.status === "done") return `<span class="pill ok">${esc(t("Downloaded"))} ✓ <span class="muted">${humanBytes(d.downloaded_bytes || d.total_bytes || 0)}</span></span> <button class="tiny danger" data-on-click="deleteOsm(${c})">${esc(t("Delete"))}</button>`;
      if (d.status === "downloading") {
        const pct = d.percent || 0;
        return `<span class="pill">${esc(t("Downloading"))} ${ooLtrIsolate(pct + "%")}</span> <progress max="100" value="${pct}" style="width:110px;vertical-align:middle"></progress> <span class="muted" style="font-size:12px">${humanBytes(d.downloaded_bytes)}${d.total_bytes ? ` / ${humanBytes(d.total_bytes)}` : ""}</span> <button class="tiny secondary" data-on-click="pauseOsm(${c})">${esc(t("Pause"))}</button>`;
      }
      // R768/R769: held by a transport change; the hover says why, and the queue's ONE control resumes it
      const heldBtn = `<button class="tiny secondary" title="${esc(t("Resume every held download, in queue order, through the transport now in force."))}" data-on-click="jobResumeQueue(${esc(JSON.stringify(d.resume_token || ""))})">${esc(_resumeQueueLabel(t, d.resume_transport))}</button>`;
      if (d.status === "queued" && d.held_by === "settings") return `<span class="pill warn" title="${esc(t("Held because the safety settings could not be read: nothing is sent until they can be read again. Resume the queue once they can be read."))}">${esc(t("Held: the settings could not be read"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "unprotected") return `<span class="pill warn" title="${esc(t("Held because protected mode was switched off: this download had started, or was queued, through your proxy. It does not go on over the direct connection until you resume the queue."))}">${esc(t("Held: protected mode was switched off"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "proxy") return `<span class="pill warn" title="${esc(t("Held because the proxy was changed: this download had started, or was queued, through another proxy. Resume the queue to download it through the proxy now set."))}">${esc(t("Held: the proxy was changed"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by === "unverified") return `<span class="pill warn" title="${esc(t("Held because the app cannot confirm the transport this download was queued under: it was queued before the app was restarted or updated. Resume the queue to download it through the transport now in force."))}">${esc(t("Held: queued before a restart"))}</span> ${heldBtn}`;
      if (d.status === "queued" && d.held_by) return `<span class="pill warn" title="${esc(t("Held because protected mode was switched on: this download had started, or was queued, over a direct connection. Resume the queue to download it through your proxy."))}">${esc(t("Held: protected mode was switched on"))}</span> ${heldBtn}`;
      if (d.status === "queued") return `<span class="pill warn">${esc(t("Queued"))}</span> <button class="tiny secondary" data-on-click="deleteOsm(${c})">${esc(t("Cancel"))}</button>`;
      const resume = `<button class="tiny secondary" data-on-click="resumeOsm(${c}, this)">${esc(t("Resume"))}</button> <button class="tiny danger" data-on-click="deleteOsm(${c})">${esc(t("Delete"))}</button>`;
      if (d.status === "paused" && d.paused_by === "airplane") return `<span class="pill warn">${esc(t("Paused: airplane mode is on"))}</span> ${resume}`;
      return `<span class="pill ${d.status === "error" ? "err" : "warn"}" title="${esc(d.error || "")}">${esc(d.status === "error" ? t("Failed") : t("Paused"))}</span> ${resume}`;
    }
    function _osmHistCutLine(c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const name = esc(_osmPickLabel(c.alpha3, c.alpha3));
      if (c.status === "ingesting") return `<li>${name} · <span class="pill">${esc(t("Reading…"))}</span></li>`;
      if (c.status !== "complete") return `<li>${name} · <span class="pill err" title="${esc(c.error || "")}">${esc(t("Reading failed"))}</span></li>`;
      const k = c.counts || {};
      const facts = osmTf("{objects} objects, {versions} versions ({created} created, {deleted} deleted), read in {seconds} s", {
        objects: fmtNum(k.objects_read || 0), versions: fmtNum(k.versions_read || 0),
        created: fmtNum(k.rows_created || 0), deleted: fmtNum(k.rows_deleted || 0),
        seconds: fmtNum(Math.round(c.ingest_seconds || 0)) });
      const asOf = c.history_vintage ? osmTf("history as of {date}", { date: ooIsoDate(c.history_vintage) }) : t("the file states no date");
      return `<li>${name} · <span class="pill ok">${esc(asOf)}</span> <span class="muted">${esc(facts)}</span></li>`;
    }
    function _renderOsmHistory() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const osmTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const host = $("osm-hist-body"), h = _osmHistory; if (!host || !h) return;
      const dl = h.download || {};
      const hover = osmTf("Estimate from memory, reviewed {date}; read the exact size before downloading.", { date: dl.size_as_of || "" });
      const cuts = h.cuts == null
        ? `<div class="muted">${esc(t("The countries' history could not be read (is the database locked?)."))}</div>`
        : (h.cuts.length ? `<ul class="compact">${h.cuts.map(_osmHistCutLine).join("")}</ul>`
          : `<div class="muted">${esc(t("No country's history has been read yet."))}</div>`);
      host.innerHTML = `<div class="osm-region-row">
          <span class="osm-region-name"><strong>${esc(t(dl.name || "Whole planet, full history"))}</strong> <span class="muted">· ~${humanBytes(dl.size_estimate_bytes || 0)}</span> <span class="muted" title="${esc(hover)}">${esc(t("estimate"))}</span></span>
          <span style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">${_osmHistDownloadCell(dl.code || "planet-history")}</span>
        </div>${_osmHistSizeLine()}
        <h3 style="margin:10px 0 4px">${esc(t("Countries read from it"))}</h3>${cuts}
        <div class="card-caveat">${esc(t(h.gap || ""))}</div>
        <div class="hint">${esc(t(h.method || ""))}</div>`;
    }
    async function osmHistoryReadSize(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!await ensureOnline(t("Read the size of the full-history planet"))) return;
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Reading…")); }
      const code = ((_osmHistory || {}).download || {}).code || "planet-history";
      try { _osmHistorySize = await api("/api/geo/downloads/size?code=" + encodeURIComponent(code) + "&consent=true", {method: "POST"}); }
      catch (e) { toast(_failMsg("Size check failed: {error}", e), "err"); }
      _renderOsmHistory();
    }
    async function osmHistoryDownload(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Starting…")); }
      if (!await ensureOnline(t("Download the full-history planet"))) { _renderOsmHistory(); return; }
      const code = ((_osmHistory || {}).download || {}).code || "planet-history";
      try {
        await api("/api/geo/downloads/start", { method: "POST", body: JSON.stringify({ code }) });
        toast(t("Download started.")); _osmPoll();
      } catch (e) { toast(_failMsg("Start failed: {error}", e), "err"); _renderOsmHistory(); }
    }

    // -- Official statistics producers (Group N): the curated directory + the --- //
    //    one-click "add producers to my sources" action. A producer with a known  //
    //    news section registers ENABLED and is crawled from there; one without    //
    //    registers disabled, because its home URL is a dataset portal (ruling 9). //
    //    Descriptive only: NO figures, NO score, NO verdict label (ruling #50 —   //
    //    a producer is a STANCED source, stated as a caveat; the user judges).    //
    //    home URLs open the LOCAL link-preview first (extLink, invariant #6/#6e). //
    // The directory's last payload: its country hovers are localised at render, so a
    // language switch redraws it from this -- never a refetch -- or RUS kept hovering
    // "Russia" on a French page until a reload (2026-09-27 re-walk, L-3).
    let _statAgenciesLast = null;
    function repaintStatAgenciesFromCache() {
      const box = $("stat-agencies");
      if (_statAgenciesLast && box && box.querySelector("table")) _renderStatAgencies(_statAgenciesLast);
    }
    async function loadStatAgencies() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("stat-agencies"); if (!box) return;
      // Row 372(b): the status lines are drawn live; the directory drawn over them lets the box go.
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        _statAgenciesLast = await api("/api/stats/agencies");
        _renderStatAgencies(_statAgenciesLast);
      } catch (e) {
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load the statistics directory."))}</div>`);
      }
    }
    function _renderStatAgencies(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("stat-agencies"); if (!box) return;
      const ags = d.agencies || [];
      const cov = $("stat-coverage");
      if (cov) {
        // Honest coverage line: how many continents have at least one national producer.
        const n = (d.continents_covered || []).length;
        // Keyed frames with grouped numbers (R14): "12 producers" welded a raw count
        // to an English noun.
        cov.textContent = _mapTf("Continents covered: {n}", { n: fmtNum(n, 0) })
          + " · " + (ags.length === 1 ? _mapTf("{n} producer", { n: fmtNum(1, 0) })
            : _mapTf("{n} producers", { n: fmtNum(ags.length, 0) }));
        // Q1147: how far the directory is from the planned build, as counts only. The
        // method and caveat ride in the hover bubble, not as more visible text.
        const dp = d.directory_progress;
        if (dp && dp.listed != null) {
          cov.textContent += " · " + _mapTf("News page verified for {n} of {m} (about {p} planned)",
            { n: fmtNum(dp.news_url_confirmed || 0, 0), m: fmtNum(dp.listed, 0), p: fmtNum(dp.planned_about || 0, 0) });
          // The method and caveat are the server's fixed sentences, each a locale key, so the hover
          // reads in the UI language (a caveat surface ships x12; the 0.6 row A walk found it English-only).
          cov.title = [dp.method, dp.caveat].filter(Boolean).map((s) => t(s)).join(" ");
        } else cov.title = "";
      }
      if (!ags.length) { box.innerHTML = `<div class="muted">${esc(t("No producers listed."))}</div>`; return; }
      // The API already orders international-first, then by region, then name —
      // render in that order (no client re-sort needed). Scope is labelled, not raw.
      const scope = (s) => s === "international" ? t("International")
        : s === "national" ? t("National") : (s || "");
      const rows = ags.map(a => `<tr>
          <td><strong>${esc(a.name)}</strong>${a.acronym ? ` <span class="muted">(${esc(a.acronym)})</span>` : ""}</td>
          <td>${esc(scope(a.scope))}</td>
          <td>${a.country ? ooCountryCell(a.country) : "<span class=\"muted\">—</span>"}</td>
          <td>${esc(a.region || "")}</td>
          <td>${a.home_url ? extLink(a.home_url, a.home_url) : ""}</td>
        </tr>`).join("");
      box.innerHTML = `<table>
        <tr><th>${esc(t("Name"))}</th><th>${esc(t("Scope"))}</th><th>${esc(t("Country"))}</th>`
        + `<th>${esc(t("Region"))}</th><th>${esc(t("Official site"))}</th></tr>${rows}</table>`;
      // The API caveat travels with the data, visible by default (informed consent).
      if (d.caveat) box.innerHTML += `<div class="hint" style="margin-top:8px">${ooSaidHtml(d, "caveat")}</div>`;
    }
    async function ingestStatSources() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const msg = $("stat-ingest-msg"), btn = $("stat-ingest-btn");
      if (!confirm(t("Add every official-statistics producer to your sources? Those with a known news section are enabled and collected; the rest stay disabled until that address is researched."))) return;
      if (btn) btn.disabled = true;
      if (msg) ooLive(msg, () => t("Registering…"));
      try {
        // LOCAL DB write — the endpoint opens ZERO external sockets, so this works in
        // airplane mode and never needs the network-consent gate (no ensureOnline).
        const d = await api("/api/stats/sources/ingest", { method: "POST" });
        const n = (x) => fmtNum(x || 0, 0);
        if (msg) {
          // The enabled / awaiting split is the point of the news_url field: it says
          // exactly how many producers still need a researched news section before
          // they can be collected. Shown whenever anything was created.
          // label: value through the shared frame (R14), the house style this file
          // states beside the dump sizes: "12 created" welded a count to an English
          // participle that agrees with nothing in most of the twelve locales.
          // Row 372(b): drawn live from `d`, so a language switch redraws the tally (no request).
          ooLiveHtml(msg, () => {
            const split = d.created
              ? ` · ${ooLabelHtml(esc(t("enabled")), esc(n(d.enabled)))} · ${ooLabelHtml(esc(t("awaiting a news section URL")), esc(n(d.awaiting_news_url)))}`
              : "";
            return ooLabelHtml(esc(t("created")), `<b>${esc(n(d.created))}</b>`)
              + ` · ${ooLabelHtml(esc(t("already present")), esc(n(d.skipped_existing)))}`
              + split
              + (d.skipped_no_domain ? ` · ${ooLabelHtml(esc(t("skipped (no domain)")), esc(n(d.skipped_no_domain)))}` : "")
              + (d.caveat ? `<div class="muted" style="margin-top:5px">${ooSaidHtml(d, "caveat")}</div>` : "");
          });
        }
        toast(t("Statistics producers registered."), "ok");
      } catch (e) {
        // In the error colour, not the floating .note toast box (R3), and through the
        // shared label frame (R2) -- it read "producers.: <error>".
        const why = e.message;
        if (msg) ooLiveHtml(msg, () => `<span style="color:var(--err)">${ooLabelHtml(esc(t("Could not register the producers")), esc(why))}</span>`);
        else toast(t("Could not register the producers."), "err");
      } finally { if (btn) btn.disabled = false; }
    }

    // -- Official figures (Group N): consented fetch · vintaged store · triangulation.
    // English-only strings here (matching the keyword-explorer / diagnostics Settings
    // sub-features) so i18n stays 100% with zero new keys; the BACKEND enforces the
    // honesty contract (no score, gaps as null, side-by-side never averaged). The ONE
    // exception is the consent popup's reason: that popup is the informed-consent
    // instrument, and every consent string ships in all twelve locales. The fetch
    // line's own messages and tally are keyed too (the 2026-09-27 leftovers, W4):
    // they answer the button beside them, in the language the rest of the tab is in.
    // A figure keeps the three fraction digits it always showed (a revision of
    // 101.234 -> 101.236 must not round into "101.2 -> 101.2"), through fmtNum,
    // not the browser's locale (W18).
    function _statfigFmt(v) { return v === null || v === undefined ? "—" : fmtNum(Number(v), 3); }
    // A published aggregate's name ("European Union") arrives in English from the
    // server; the shared area cell shows it in the hover as given, so it is put
    // through t() here, the one place these tables read it (W8).
    function _statAreaLocal(rows) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return (rows || []).map((r) => (r && r.area_name ? { ...r, area_name: t(r.area_name) } : r));
    }
    async function fetchStatFigure() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const src = $("statfig-source").value;
      const series = ($("statfig-series").value || "").trim();
      const country = ($("statfig-country").value || "").trim() || "all";
      const msg = $("statfig-msg"), btn = $("statfig-fetch");
      if (!series) { if (msg) ooLive(msg, () => t("Enter an indicator or dataset id first.")); return; }
      // The fetch egresses over the configured transport -> the ONE consent popup.
      if (typeof ensureOnline !== "function" || !await ensureOnline(t("Fetch official statistics figures"))) return;
      const body = src === "worldbank"
        ? { source: "worldbank", indicator: series, country }
        : { source: "eurostat", dataset: series };
      if (btn) btn.disabled = true;
      if (msg) ooLive(msg, () => t("Fetching…"));
      try {
        const d = await api("/api/stats/figures/fetch", { method: "POST", body: JSON.stringify(body) });
        // _govTf, the file's own interpolating helper (see runSeriesCorpus), never a
        // local binding: an identity fallback would print "{fetched}" to the reader.
        // Row 372(b): drawn live from `d`, so a language switch redraws the tally (no request).
        if (msg) ooLiveHtml(msg, () => {
          const tally = _govTf("{fetched} fetched · {stored} stored · {duplicate} already had this vintage · {gaps} published gaps", {
            fetched: "\u0001", stored: fmtNum(d.stored || 0, 0),
            duplicate: fmtNum(d.duplicate || 0, 0), gaps: fmtNum(d.gaps || 0, 0),
          });
          return esc(tally).replace("\u0001", () => `<b>${fmtNum(d.fetched || 0, 0)}</b>`)
            // The fetch's caveat is the endpoint's fixed sentence, a key (W4).
            + (d.caveat ? `<div class="muted" style="margin-top:5px">${esc(t(d.caveat))}</div>` : "");
        });
        $("statfig-view-series").value = series;
        loadStatFigures();
      } catch (e) {
        // Honest verdicts: 409 = airplane mode refusal, 502 = transport/endpoint failure.
        // In the error colour, not the floating .note toast box (the B13 import-dialog fix).
        if (msg) ooLiveHtml(msg, () => `<span style="color:var(--err)">${esc(_failMsg("Fetch failed: {error}", e))}</span>`);
      } finally { if (btn) btn.disabled = false; }
    }
    // The figures and anomalies tables are drawn in the reader's language (R7, R8), so
    // each keeps the payload it last drew: a language switch redraws it from there
    // (repaintStatTablesFromCache -> loadX(true), called from app-boot's one
    // oo:langchange listener) rather than leaving the numbers-bearing lines in the
    // language they were drawn in, and without a second request.
    let _statFigLast = null, _statRevLast = null;
    // The one figure whose revision trail is open under the table (null: none).
    let _statVint = null;
    // A number inside a sentence, isolated so an RTL page cannot reorder it (R7).
    function _statIso(x) { return "\u2068" + String(x) + "\u2069"; }
    async function loadStatFigures(fromCache) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const box = $("statfig-table"); if (!box) return;
      if (!(fromCache === true && _statFigLast)) {
        const series = ($("statfig-view-series").value || "").trim();
        _statVint = null;
        box.innerHTML = `<div class="muted">${esc(t("Loading…"))}</div>`;
        try {
          const qs = series ? "?series_id=" + encodeURIComponent(series) : "";
          _statFigLast = { d: await api("/api/stats/figures" + qs) };
        } catch (e) {
          _statFigLast = { error: e.message };
        }
      }
      if (_statFigLast.error != null) {
        box.innerHTML = `<div class="muted">${esc(_mapTf("Could not load figures: {error}", { error: _statFigLast.error }))}</div>`;
        return;
      }
      const d = _statFigLast.d || {};
      const figs = _statAreaLocal(d.figures);
      if (!figs.length) { box.innerHTML = `<div class="muted">${esc(t("No stored figures yet — fetch some above."))}</div>`; return; }
      // The AREA through the shared statistics cell (the 2026-09-26 leftovers, Y10): the
      // alpha-3 on screen, the localised name or "published aggregate" in the hover, the
      // non-ISO disclosure for XKX -- from the classification the server sends beside
      // each code. It printed the producer's code bare, with no hover at all.
      // Each row opens its own revision trail (GET /api/stats/figures/vintages): the table
      // shows the LATEST vintage only, so an earlier published value was stored and
      // unreachable. One delegated listener on the box, wired once.
      const th = (k, right) => `<th${right ? ' style="text-align:right"' : ""}>${esc(t(k))}</th>`;
      const vk = (f) => [f.agency, f.series_id, f.ref_area, f.time_period].join("\u0001");
      const vBtnTitle = t("Every stored version of this figure, oldest first");
      const rows = figs.map((f, i) => {
        const open = !!(_statVint && _statVint.key === vk(f));
        return `<tr>
          <td>${esc(f.agency)}</td><td>${esc(f.series_id)}</td><td>${ooAreaCell(f.ref_area, f.area_kind, f.area_name)}</td>
          <td>${esc(f.time_period)}</td><td style="text-align:right">${_statfigFmt(f.value)}</td>
          <td>${esc(f.unit || "")}</td><td>${esc(f.adjustment || "")}</td><td>${esc(f.base_year || "")}</td>
          <td><button type="button" class="ghost tiny" data-statvint="${i}" aria-expanded="${open}" title="${esc(vBtnTitle)}">${esc(t("Show"))}</button></td>
        </tr>`;
      }).join("");
      if (!box._statVintWired) {
        box._statVintWired = true;
        box.addEventListener("click", (ev) => {
          const b = ev.target && ev.target.closest ? ev.target.closest("button[data-statvint]") : null;
          if (b) _statLoadVintages(Number(b.dataset.statvint));
        });
      }
      // The open trail, drawn from what it last fetched so a language switch redraws it
      // too. Each version's change is shown against the one before it only when both
      // share unit, adjustment and base year; across a basis change it is "—", never a
      // difference between two different quantities.
      let vint = "";
      const vf = _statVint ? figs.find((f) => vk(f) === _statVint.key) : null;
      if (vf && _statVint.loading) {
        vint = `<div class="muted" style="margin-top:10px">${esc(t("Loading…"))}</div>`;
      } else if (vf && _statVint.error != null) {
        vint = `<div class="muted" style="margin-top:10px">${esc(_mapTf("Could not load the versions: {error}", { error: _statVint.error }))}</div>`;
      } else if (vf && _statVint.d) {
        const vd = _statVint.d, vs = vd.vintages || [];
        const same = (a, b) => a && b && (a.unit || "") === (b.unit || "")
          && (a.adjustment || "") === (b.adjustment || "") && (a.base_year || "") === (b.base_year || "");
        const vrows = vs.map((v, j) => {
          const prev = j > 0 ? vs[j - 1] : null;
          const num = (x) => x !== null && x !== undefined && isFinite(Number(x));
          const ch = (prev && same(prev, v) && num(prev.value) && num(v.value))
            ? _statfigFmt(Number(v.value) - Number(prev.value)) : "—";
          return `<tr><td>${esc(fmtDateTime(v.extracted_at) || String(v.extracted_at || ""))}</td>`
            + `<td style="text-align:right">${_statfigFmt(v.value)}</td><td style="text-align:right">${ch}</td>`
            + `<td>${esc(v.unit || "")}</td><td>${esc(v.adjustment || "")}</td><td>${esc(v.base_year || "")}</td></tr>`;
        }).join("");
        const vhint = _mapTf("{n} stored versions of {series} · {area} · {period}, oldest first", {
          n: _statIso(fmtNum(vd.count != null ? vd.count : vs.length, 0)), series: vf.series_id,
          area: vf.ref_area, period: vf.time_period });
        vint = `<div class="statfig-vint" style="margin-top:12px"><div class="hint">${esc(vhint)}</div>`
          + `<table><tr>${th("Stored on")}${th("Value", true)}${th("Change in value", true)}`
          + `${th("Unit")}${th("SA/NSA")}${th("Base yr")}</tr>${vrows}</table>`
          // The store's fixed caveat, visible beside the numbers it qualifies (R685).
          + `<p class="card-caveat" style="margin-top:6px">${esc(t(vd.caveat || "Revisions are preserved as evidence; no vintage is treated as the single truth."))}</p></div>`;
      }
      // ONE keyed frame, its numbers grouped and isolated (R7): the English hint had its
      // two numbers reordered around "of" on an Arabic page.
      const hint = _mapTf("Showing {shown} of {total} · latest vintage", {
        shown: _statIso(fmtNum(d.shown || figs.length, 0)), total: _statIso(fmtNum(d.count || figs.length, 0)) });
      box.innerHTML = `<div class="hint">${esc(hint)}</div>
        <table><tr>${th("Agency")}${th("Series")}${th("Area")}${th("Period")}${th("Value", true)}`
        + `${th("Unit")}${th("SA/NSA")}${th("Base yr")}${th("Versions")}</tr>${rows}</table>`
        // The store's fixed caveat, keyed x12 like the headers above (L-4's class: it
        // said "A None value" and stayed English under translated headers).
        + (d.caveat ? `<div class="hint" style="margin-top:8px">${esc(t(d.caveat))}</div>` : "")
        + vint;
    }
    // Open (or close, on a second click) one figure's revision trail. Keyed by the
    // observation, not the row number, so a reload that reorders rows cannot show one
    // figure's history under another.
    async function _statLoadVintages(i) {
      const figs = (_statFigLast && _statFigLast.d && _statFigLast.d.figures) || [];
      const f = figs[i]; if (!f) return;
      const key = [f.agency, f.series_id, f.ref_area, f.time_period].join("\u0001");
      if (_statVint && _statVint.key === key && !_statVint.loading) { _statVint = null; loadStatFigures(true); return; }
      _statVint = { key, loading: true };
      loadStatFigures(true);
      let next;
      try {
        const qs = "?agency=" + encodeURIComponent(f.agency) + "&series_id=" + encodeURIComponent(f.series_id)
          + "&ref_area=" + encodeURIComponent(f.ref_area) + "&time_period=" + encodeURIComponent(f.time_period);
        next = { key, d: await api("/api/stats/figures/vintages" + qs) };
      } catch (e) {
        next = { key, error: e.message };
      }
      if (_statVint && _statVint.key === key) { _statVint = next; loadStatFigures(true); }
    }
    // Redraw the two statistics tables from what they last drew, in the language now
    // current. Only what is on screen: a table never loaded stays unloaded.
    function repaintStatTablesFromCache() {
      if (_statFigLast) loadStatFigures(true);
      if (_statRevLast) loadRevisionAnomalies(true);
    }
    async function triangulateStatSeries() {
      const box = $("statfig-tri"); if (!box) return;
      const series = ($("statfig-view-series").value || "").trim();
      if (!series) { box.innerHTML = `<div class="muted">Enter a series id above to triangulate.</div>`; return; }
      box.innerHTML = `<div class="muted">Loading…</div>`;
      try {
        const d = await api("/api/stats/triangulate?series_id=" + encodeURIComponent(series));
        const cells = _statAreaLocal(d.cells);
        if (!cells.length) { box.innerHTML = `<div class="muted">No producers stored for "${esc(series)}" yet.</div>`; return; }
        const cellHtml = cells.map(c => {
          const cols = c.producers.map(p => `${esc(p.agency)}: <b>${_statfigFmt(p.value)}</b>${p.unit ? " " + esc(p.unit) : ""}`).join(" &nbsp;·&nbsp; ");
          const cmp = c.comparability || {};
          const flag = cmp.comparable
            ? `<span class="pill ok">comparable</span>`
            : `<span class="pill warn">not comparable — differs on ${esc((cmp.differs_on||[]).join(", "))}</span>`;
          return `<tr><td>${ooAreaCell(c.ref_area, c.area_kind, c.area_name)}</td><td>${esc(c.time_period)}</td><td>${c.n_producers}</td><td>${cols}</td><td>${flag}</td></tr>`;
        }).join("");
        box.innerHTML = `<table><tr><th>Area</th><th>Period</th><th>#</th><th>Producers (side by side)</th><th>Comparability</th></tr>${cellHtml}</table>`
          + (d.caveat ? `<div class="hint" style="margin-top:8px">${ooSaidHtml(d, "caveat")}</div>` : "");
      } catch (e) { box.innerHTML = `<div class="muted">Could not triangulate: ${esc(e.message)}</div>`; }
    }
    // -- Revision anomalies (the reliable-memory check): History must not be silently
    //    rewritten. Retrospective, names the shape not the intent, no score. Keyed x12 (R8).
    async function loadRevisionAnomalies(fromCache) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const box = $("statfig-revisions"); if (!box) return;
      if (!(fromCache === true && _statRevLast)) {
        const series = ($("statfig-view-series").value || "").trim();
        box.innerHTML = `<div class="muted">${esc(t("Loading…"))}</div>`;
        try {
          const qs = series ? "?series_id=" + encodeURIComponent(series) : "";
          _statRevLast = { d: await api("/api/stats/revision-anomalies" + qs) };
        } catch (e) {
          _statRevLast = { error: e.message };
        }
      }
      if (_statRevLast.error != null) {
        box.innerHTML = `<div class="muted">${esc(_mapTf("Could not check revision anomalies: {error}", { error: _statRevLast.error }))}</div>`;
        return;
      }
      const d = _statRevLast.d || {};
      // The area through the same shared cell the figures table uses (W5): the server
      // now sends area_kind/area_name beside each ref_area, as B13 did for figures.
      const items = _statAreaLocal(d.anomalies);
      if (!items.length) {
        box.innerHTML = `<div class="muted">${esc(t("No revision anomalies. A figure needs several prior revisions before an outlier can be judged, and only a recent revision unusually large for its own history is flagged."))}</div>`;
        return;
      }
      const rows = items.map(a => {
        const rel = (a.rel_change != null) ? ` <span class="muted">(${ooLtrIsolate((a.rel_change * 100).toFixed(1) + "%")})</span>` : "";
        return `<tr>
          <td>${esc(a.agency)}</td><td>${esc(a.series_id)}</td><td>${ooAreaCell(a.ref_area, a.area_kind, a.area_name)}</td><td>${esc(a.time_period)}</td>
          <td style="text-align:right">${_statfigFmt(a.from_value)} → ${_statfigFmt(a.to_value)}</td>
          <td style="text-align:right">${_statfigFmt(a.abs_change)}${rel}</td>
          <td style="text-align:right">${(a.robust_z).toFixed(1)}</td>
          <td style="text-align:right">${a.n_prior_revisions}</td>
          <td>${esc(a.revised_at)}</td></tr>`;
      }).join("");
      // ONE keyed frame, label: value in form so no count has to agree with a word (R8).
      const hint = _mapTf("Flagged: {n} · robust z ≥ {z} · prior revisions ≥ {k}", {
        n: _statIso(fmtNum(items.length, 0)), z: _statIso(String(d.z_min)), k: _statIso(String(d.min_prior_revisions)) });
      // The column is the SIZE of the revision, a noun -- "Change" is keyed as the verb
      // (Modifier, 更改) for the buttons that use it, so the header has its own key (R8).
      const th = (k, right) => `<th${right ? ' style="text-align:right"' : ""}>${esc(t(k))}</th>`;
      box.innerHTML = `<div class="hint">${esc(hint)}</div>`
        + `<table><tr>${th("Agency")}${th("Series")}${th("Area")}${th("Period")}`
        + `${th("From → to", true)}${th("Change in value", true)}`
        + `${th("Robust z", true)}${th("Priors", true)}${th("Revised at")}</tr>${rows}</table>`
        + (d.method ? `<div class="hint" style="margin-top:8px">${ooSaidHtml(d, "method")}</div>` : "")
        + (d.caveat ? `<div class="hint" style="margin-top:6px">${ooSaidHtml(d, "caveat")}</div>` : "");
    }
    // -- Honest stat chart: draws /api/stats/figures/series via ooViz.statChartGeometry.
    //    A comparability segment (unit/base-year/SA-NSA change) is its OWN path — never
    //    joined; a gap is a break, never interpolated. role=img + a .sr-only data table.
    function _fmtYearTick(v) { return Number.isInteger(v) ? String(v) : v.toFixed(1); }
    async function renderStatChart() {
      const box = $("statfig-chart"); if (!box) return;
      const series = ($("statfig-view-series").value || "").trim();
      const area = ($("statfig-view-area").value || "").trim();
      if (!series || !area) { box.innerHTML = `<div class="muted">Enter a series id and an area (e.g. FRA) to chart it over time.</div>`; return; }
      if (typeof ooViz === "undefined") { box.innerHTML = `<div class="muted">Chart toolkit unavailable.</div>`; return; }
      box.innerHTML = `<div class="muted">Loading…</div>`;
      try {
        const d = await api("/api/stats/figures/series?series_id=" + encodeURIComponent(series) + "&ref_area=" + encodeURIComponent(area));
        const segs = d.segments || [];
        const total = segs.reduce((acc, s) => acc + ((s.points || []).length), 0);
        if (!total) { box.innerHTML = `<div class="muted">No figures stored for "${esc(series)}" / "${esc(area)}". Fetch some above first.</div>`; return; }
        const W = 640, H = 240;
        const g = ooViz.statChartGeometry(d, { width: W, height: H });
        const yLines = g.yTicks.map(t =>
          `<line x1="${g.pad.l}" y1="${t.y.toFixed(1)}" x2="${W - g.pad.r}" y2="${t.y.toFixed(1)}" stroke="var(--muted)" stroke-width="1" opacity="0.28"/>`
          + `<text x="${g.pad.l - 6}" y="${(t.y + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--muted)">${esc(_statfigFmt(t.value))}</text>`).join("");
        const xLabels = g.xTicks.map(t =>
          `<text x="${t.x.toFixed(1)}" y="${H - g.pad.b + 14}" text-anchor="middle" font-size="10" fill="var(--muted)">${esc(_fmtYearTick(t.value))}</text>`).join("");
        const paths = g.paths.map(p => `<path d="${esc(p.d)}" fill="none" stroke="var(--accent)" stroke-width="1.75"/>`).join("");
        const unit = (segs[0] && segs[0].unit) ? segs[0].unit : "";
        const breaks = g.nSegments > 1 ? ` · ${g.nSegments} segments (comparability breaks not joined)` : "";
        const aria = `${esc(series)} for ${esc(area)}: ${total} points, ${_fmtYearTick(g.timeDomain[0])} to ${_fmtYearTick(g.timeDomain[1])}${unit ? ", " + esc(unit) : ""}`;
        const trows = segs.flatMap(s => (s.points || []).map(p =>
          `<tr><td>${esc(p.period)}</td><td>${p.value == null ? "—" : esc(_statfigFmt(p.value))}</td><td>${esc(s.unit || "")}</td></tr>`)).join("");
        box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${aria}" style="max-width:${W}px;height:auto">${yLines}${xLabels}${paths}</svg>`
          + `<div class="hint">${total} points · ${esc(area)}${unit ? " · " + esc(unit) : ""}${breaks}</div>`
          + `<table class="sr-only"><caption>Stored values</caption><tr><th>Period</th><th>Value</th><th>Unit</th></tr>${trows}</table>`
          + (d.caveat ? `<div class="hint" style="margin-top:6px">${ooSaidHtml(d, "caveat")}</div>` : "");
      } catch (e) { box.innerHTML = `<div class="muted">Could not chart: ${esc(e.message)}</div>`; }
    }
    // -- Stat choropleth (§5B Phase C): colour a world map by one indicator, through the
    // ONE ooMap component + the node-tested ooViz.choroplethData honesty gate. English-only
    // (matches the chart panel). The cells carry iso2 (backend bridge), so no frontend ISO
    // map is needed. Browser-unverified per fork-3.
    // What the map last drew and the controls it was drawn for, so a language switch can
    // redraw ooMap's own legend, contested line and worldview picker (t()'d at render)
    // from the payload it holds -- never a fetch (row R, R4). This panel's own method and
    // caveat stay English by the design recorded above; the map chrome is ooMap's.
    let _statMapLast = null;
    async function renderStatMap() {
      const host = $("statfig-map"); if (!host) return;
      const meta = $("statfig-map-meta");
      const series = ($("statfig-view-series").value || "").trim();
      const agency = (($("statfig-map-agency") || {}).value || "").trim();
      const isLevel = !!($("statfig-map-level") && $("statfig-map-level").checked);
      if (!series) { host.innerHTML = `<div class="muted">Enter a series id above, then Map by country.</div>`; if (meta) meta.textContent = ""; return; }
      if (typeof ooViz === "undefined") { host.innerHTML = `<div class="muted">Map toolkit unavailable.</div>`; return; }
      host.innerHTML = `<div class="muted">Loading…</div>`;
      try {
        const q = "/api/stats/map?series_id=" + encodeURIComponent(series) + (agency ? "&agency=" + encodeURIComponent(agency) : "");
        const d = await api(q);
        _statMapLast = { d, series, isLevel };
        await _statMapDraw(host, meta, d, series, isLevel);
      } catch (e) { host.innerHTML = `<div class="muted">Could not map: ${esc(e && e.message || e)}</div>`; }
    }
    function repaintStatMapFromCache() {
      const host = $("statfig-map");
      // The LEVEL map draws a ranked table, not the choropleth svg, and its refusal
      // line, caveat and aggregate hovers are translated when drawn (B30, L-5): it is a
      // drawn map too. A "Loading…" or "Could not map" host holds neither.
      if (!_statMapLast || !host || !host.querySelector("svg#oo-choro, table")) return;
      const { d, series, isLevel } = _statMapLast;
      _statMapDraw(host, $("statfig-map-meta"), d, series, isLevel)
        .catch((e) => { host.innerHTML = `<div class="muted">Could not map: ${esc(e && e.message || e)}</div>`; });
    }
    async function _statMapDraw(host, meta, d, series, isLevel) {
      const cells = d.cells || [];
      if (!cells.length) { host.innerHTML = `<div class="muted">No stored figures for "${esc(series)}". Fetch some above first.</div>`; if (meta) meta.textContent = ""; return; }
      const iso2By = {}, areaBy = {};
      cells.forEach(c => { iso2By[c.ref_area] = c.iso2; areaBy[c.ref_area] = c; });
      // The node-tested comparability gate: only areas on the modal basis are colour-eligible.
      const cd = ooViz.choroplethData(cells.map(c => ({
        ref_area: c.ref_area, value: c.value, unit: c.unit, base_year: c.base_year,
        adjustment: c.adjustment, time_period: c.time_period,
      })), { kind: isLevel ? "level" : "normalized" });
      const multi = d.multi_producer ? "  Several producers report this series — pin a producer above; the map never averages them." : "";
      if (cd.mode === "symbols") {
        // A LEVEL: we do NOT fake a level choropleth (a big country would look like 'more'
        // just for being big). Honest refusal + the comparable values as a ranked list.
        const ranked = cd.cells.filter(c => c.comparable && typeof c.value === "number")
          .sort((a, b) => b.value - a.value).slice(0, 30)
          // A published aggregate (WLD/HIC/EAS) is disclosed as one through the
          // server's classification; a country keeps the ordinary code + name (L13).
          .map(c => `<tr><td>${ooAreaCell(iso2By[c.area] || c.area, (areaBy[c.area] || {}).area_kind, (areaBy[c.area] || {}).area_name)}</td><td style="text-align:right">${esc(fmtNum(c.value))}</td></tr>`).join("");
        host.innerHTML = `<div class="muted">${esc(cd.refusalReason || "")}</div>`
          + (ranked ? `<table style="margin-top:6px"><tr><th>Area</th><th style="text-align:right">Value</th></tr>${ranked}</table>` : "");
        if (meta) meta.textContent = cd.caveat + multi;
        return;
      }
      const values = {}, names = {};
      cd.cells.forEach(c => {
        if (!c.comparable) return;            // incomparable basis / no value → no-data hatch
        const iso2 = iso2By[c.area];
        if (!iso2) return;                    // a non-country aggregate (WLD/EUU) → dropped honestly
        values[iso2] = c.value;
        names[iso2] = (typeof ooRegionName === "function") ? ooRegionName(iso2) : iso2;
      });
      const unit = (cd.basis && cd.basis.unit) || "";
      const nMapped = Object.keys(values).length;
      if (!nMapped) { host.innerHTML = `<div class="muted">No comparable, mappable figures for this series. ${esc(cd.caveat)}</div>`; if (meta) meta.textContent = ""; return; }
      await ooMap(host, {
        values, names, unit,
        valueLabel: (iso, v) => `${fmtNum(v)}${unit ? " " + unit : ""}`,
        aria: `${series} — ${nMapped} countries with comparable data`,
        method: d.method || "",
        caveat: cd.caveat + multi,
      });
      if (meta) meta.textContent = `${cd.comparableCount} comparable · ${cd.incomparableCount} on a different basis (no-data) · ${cd.noValueCount} no value`;
    }
    // -- Tracked figures (ruling #12): scheduled vintage auto-refresh. English-only.
    async function loadStatSubs() {
      const box = $("statfig-subs"); if (!box) return;
      try {
        const d = await api("/api/stats/subscriptions");
        const subs = d.subscriptions || [];
        if (!subs.length) { box.innerHTML = `<div class="muted">Nothing tracked yet — fetch a figure above to start tracking it.</div>`; return; }
        const rows = subs.map(s => {
          const what = s.indicator ? esc(s.indicator) + (s.country ? " · " + ooCountryCell(s.country) : "")
                                   : esc(s.dataset || "");
          const last = s.last_fetched_at ? fmtDateTime(s.last_fetched_at) : "never";
          return `<tr>
            <td>${esc(s.source)}</td><td>${what}</td>
            <td>every ${s.interval_days}d</td>
            <td><span class="pill ${s.enabled ? 'ok' : ''}">${s.enabled ? 'on' : 'off'}</span></td>
            <td>${esc(last)}${s.last_status ? ` <span class="muted">(${esc(s.last_status)})</span>` : ""}</td>
            <td><button class="secondary" data-on-click="toggleStatSub(${s.id}, ${!s.enabled})">${s.enabled ? 'Disable' : 'Enable'}</button>
                <button class="secondary" data-on-click="deleteStatSub(${s.id})">Remove</button></td>
          </tr>`;
        }).join("");
        box.innerHTML = `<table><tr><th>Source</th><th>Series</th><th>Interval</th><th>State</th><th>Last refresh</th><th><span class='sr-only'>Actions</span></th></tr>${rows}</table>`
          + (d.caveat ? `<div class="hint" style="margin-top:6px">${ooSaidHtml(d, "caveat")}</div>` : "");
      } catch (e) { box.innerHTML = `<div class="muted">Could not load tracked figures: ${esc(e.message)}</div>`; }
    }
    async function toggleStatSub(id, enabled) {
      try { await api("/api/stats/subscriptions/" + id, { method: "PATCH", body: JSON.stringify({ enabled }) }); loadStatSubs(); }
      catch (e) { toast(_failMsg("Could not update: {error}", e), "err"); }
    }
    async function deleteStatSub(id) {
      if (!confirm("Stop tracking this figure for auto-refresh? (Stored vintages are kept.)")) return;
      try { await api("/api/stats/subscriptions/" + id, { method: "DELETE" }); loadStatSubs(); }
      catch (e) { toast(_failMsg("Could not remove: {error}", e), "err"); }
    }
    async function refreshStatSubs() {
      try {
        const d = await api("/api/stats/subscriptions/refresh", { method: "POST" });
        toast(d.fetch_mode_changed ? ooFetchModeStopText()
          : d.skipped_offline ? "Offline — nothing refreshed (go online first)."
                                : `Refreshed ${d.refreshed || 0}, stored ${d.stored || 0} new vintage(s).`,
              d.errors ? "err" : "ok");
        loadStatSubs(); loadStatFigures();
      } catch (e) { toast(_failMsg("Refresh failed: {error}", e), "err"); }
    }

    // -- Materialise stored statistics series as corpus Articles (rulings 5/30/31) -- //
    // NOT ensureOnline-gated, deliberately: this reads figures ALREADY stored and makes
    // no network request, so asking for the network consent would teach the user that
    // the popup means nothing. The endpoint is idempotent, so the button is safe to
    // press twice -- pressing it while a run is in flight attaches to that run rather
    // than starting a second one.
    async function runSeriesCorpus() {
      // _govT / _govTf, not a local fallback: an identity fallback for a TEMPLATE
      // renders the literal "{created}" to the reader when i18n has not loaded, which
      // is exactly the broken frame the composite-string rule forbids. A node test
      // caught this in the first cut of this function -- it was the only identity
      // fallback in the file, and these two helpers already do it correctly.
      const t = _govT, tf = _govTf;
      const btn = $("statcorpus-run"), msg = $("statcorpus-msg");
      if (!msg) return;
      if (btn) btn.disabled = true;
      // Row 372(b): every line is drawn live (ooLive), so a language switch redraws it from what it holds.
      ooLive(msg, () => t("Starting…"));
      try {
        await api("/api/governments/series-corpus", {
          method: "POST", body: JSON.stringify({ agency: "worldbank" }),
        });
        // Poll to a terminal state. The tally is only meaningful once the walk ends, so
        // while it runs we show the job's own progress rather than a partial count that
        // would read as a final one.
        for (let i = 0; i < 3600; i++) {
          const st = await api("/api/governments/series-corpus/status");
          const state = st.state || "";
          if (state === "running") {
            const detail = (st.progress || {}).detail;
            ooLive(msg, () => (detail
              ? tf("Indexing series: {detail}", { detail })
              : t("Indexing series…")));
            await new Promise(r => setTimeout(r, 2000));
            continue;
          }
          if (state === "error") {
            const err = st.error;
            ooLive(msg, () => tf("Indexing failed: {error}", { error: err || t("unknown") }));
            return;
          }
          const r = st.result || {};
          // A run that was cancelled is NOT reported as finished: it says how far it got
          // and that there is more, so a partial walk can never read as a complete one.
          // WHOLE sentences, not a tally glued to a fragment with " — ": a fragment has
          // no grammar to translate, and every locale would have to re-guess the join.
          const vars = {
            created: r.created || 0, updated: r.updated || 0, unchanged: r.unchanged || 0,
          };
          const stopped = r.complete === false;
          ooLive(msg, () => (stopped
            ? tf("{created} new · {updated} updated · {unchanged} already current — stopped before the end; press it again to continue where it left off.", vars)
            : tf("{created} new · {updated} updated · {unchanged} already current — every stored series is now in the corpus.", vars)));
          return;
        }
        // The watcher gave up before the job did. Say so rather than leaving the last
        // progress line standing, which would read as a stall.
        ooLive(msg, () => t("Still indexing — follow it in the task manager."));
      } catch (e) {
        ooLive(msg, () => _failMsg("Indexing failed: {error}", e));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // -- Read a page from a downloaded dump (T14: local, zero network) ------- //
    async function loadReadableDumps() {
      const sel = $("dumpread-wiki"); if (!sel) return;
      try {
        const d = await api("/api/wiki/dumps/readable");
        const cur = sel.value;
        sel.innerHTML = (d.wikis || []).map(w => `<option value="${esc(w)}">${esc(w)}</option>`).join("")
          || `<option value="">—</option>`;
        if (cur && [...sel.options].some(o => o.value === cur)) sel.value = cur;
      } catch (e) { /* reader box is optional */ }
    }
    // Substring TITLE search over a downloaded edition's multistream index (local,
    // zero network, bounded). Honest scope: titles only — page bodies are not
    // full-text-searched (decompressing every block per query is out of scope).
    async function dumpSearchTitles() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const wiki = $("dumpread-wiki").value.trim();
      const q = $("dumpread-title").value.trim();
      const out = $("dumpread-out");
      // Errors in the error colour and plain lines otherwise (R3): `.note` is the
      // floating toast box, with its shadow and slide-in, and these are not toasts.
      if (!wiki) { ooLiveHtml(out, () => `<div style="color:var(--err)">${esc(t("No readable dump yet — download a multistream dump above; its index rides along automatically."))}</div>`); return; }
      if (!q) { ooLiveHtml(out, () => `<div style="color:var(--err)">${esc(t("Enter a page title."))}</div>`); return; }
      ooLive(out, () => t("Loading…"));
      try {
        const d = await api(`/api/wiki/dumps/search?wiki=${encodeURIComponent(wiki)}&q=${encodeURIComponent(q)}`);
        const items = d.items || [];
        // Row 372(b): drawn live from `d`, so a language switch redraws the lines (no second index scan).
        if (!items.length) {
          ooLiveHtml(out, () => `<div>${esc(t("No matching titles in this dump's index."))} <span class="muted">(${esc(_dumpScanned(d.scanned))}${d.capped ? ", " + esc(t("scan capped")) : ""})</span></div>`);
          return;
        }
        const rows = items.map(it =>
          `<li><a href="#" data-on-click="dumpReadSetTitle(${esc(JSON.stringify(it.title))});return false">${esc(it.title)}</a></li>`).join("");
        ooLiveHtml(out, () => `<div class="card"><div class="muted small">${esc(t("Title matches in your downloaded dump — click one to read its wikitext. Bodies are not full-text-searched."))} <span class="muted">(${esc(_dumpScanned(d.scanned))}${d.capped ? ", " + esc(t("scan capped")) : ""})</span></div><ul>${rows}</ul></div>`);
      } catch (e) { out.innerHTML = `<div style="color:var(--err)">${esc(e.message)}</div>`; }
    }
    // A title match in the list opens that page: the one field this touches is the page-title box (A-004).
    function dumpReadSetTitle(title) {
      const ti = $("dumpread-title"); if (ti) ti.value = title;
      return dumpReadPage();
    }
    async function dumpReadPage() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const wiki = $("dumpread-wiki").value.trim();
      const title = $("dumpread-title").value.trim();
      const out = $("dumpread-out");
      if (!wiki) { ooLiveHtml(out, () => `<div style="color:var(--err)">${esc(t("No readable dump yet — download a multistream dump above; its index rides along automatically."))}</div>`); return; }
      if (!title) { ooLiveHtml(out, () => `<div style="color:var(--err)">${esc(t("Enter a page title."))}</div>`); return; }
      ooLive(out, () => t("Loading…"));
      try {
        const d = await api(`/api/wiki/dumps/page?wiki=${encodeURIComponent(wiki)}&title=${encodeURIComponent(title)}`);
        if (!d.found) {
          ooLiveHtml(out, () => {
            let msg;
            if (d.reason === "title-not-in-index") {
              msg = `${esc(t("This title is not in the dump's index."))} <span class="muted">(${esc(_dumpScanned(d.index_lines_scanned))}, ${esc(_dumpSecs(d.scan_seconds))})</span>`;
            } else if (d.reason === "no-multistream-dump" || d.reason === "no-index") {
              msg = esc(t("No readable dump for this edition: the multistream file or its index is missing."))
                + (d.legacy_file_present ? " " + esc(t("An older single-stream file exists but cannot be random-accessed — re-download to enable reading.")) : "");
            } else {
              msg = esc(d.reason || "unreadable");
            }
            return `<div style="color:var(--err)">${msg}</div>`;
          });
          return;
        }
        _dumpPage = d;
        _renderDumpPage();
      } catch (e) { out.innerHTML = `<div style="color:var(--err)">${esc(e.message)}</div>`; }
    }
    // The last page read, so the view toggle re-renders without a second index scan
    // (a scan is seconds of local I/O -- re-paying it to change a view would be the
    // reader punishing the reader for looking).
    let _dumpPage = null, _dumpPageView = "plain";
    function dumpReadView(mode) { _dumpPageView = mode; _renderDumpPage(); }
    // READABLE IS A STRIP, AND IS NAMED AS ONE. The docket asks for "wikitext
    // rendering"; what the codebase can honestly offer is `plain_from_wikitext`, the
    // corpus pipeline's own reducer, whose docstring says it targets
    // "keyword/WWW-quality text, not rendering fidelity" -- it PEELS templates and
    // DROPS refs, tables and file links. So an infobox does not become a table here,
    // it disappears; a reader told "rendered" would conclude the page never had one.
    // Hence the label "Readable text", the caveat beside it, and the Raw view kept one
    // click away as the thing that is actually complete. True rendering stays open.
    function _renderDumpPage() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const out = $("dumpread-out"); const d = _dumpPage;
      if (!out || !d) return;
      // Row 372(b): drawn live from the page it holds, so a language switch redraws it with no second index scan.
      ooLiveHtml(out, () => {
        const meta = [
          d.match === "case-insensitive" ? t("Found via case-insensitive match.") : "",
          d.rev_timestamp ? `${t("dump revision of")} ${esc(ooIsoDate(d.rev_timestamp))}` : "",
          esc(`${_dumpScanned(d.index_lines_scanned)} · ${_dumpSecs(d.scan_seconds)}`)
        ].filter(Boolean).join(" · ");
        // The readable view is offered only when the strip actually produced text: a page
        // that is nothing but templates and tables reduces to almost nothing, and an empty
        // pane labelled "Readable text" would read as an empty PAGE.
        const plain = (d.plain || "").trim();
        const canPlain = plain.length > 0;
        const view = canPlain ? _dumpPageView : "raw";
        const seg = (m, lbl) => `<button class="ghost tiny${view === m ? " on" : ""}" `
          + `data-on-click="dumpReadView('${m}')">${esc(lbl)}</button>`;
        const toggle = canPlain
          ? `<div class="row" style="gap:6px;margin-top:6px">${seg("plain", t("Readable text"))}${seg("raw", t("Raw wikitext"))}</div>`
          : `<div class="muted small" style="margin-top:6px">${esc(t("Nothing readable survives the strip — this page is templates and tables. Showing the raw wikitext."))}</div>`;
        const note = view === "plain"
          ? t("Lexical strip, not a render — templates and infoboxes are peeled away; references, comments, tables and file links are removed; link labels are kept. Anything a template would have produced is absent rather than rendered.")
          : t("Raw wikitext (unrendered), extracted locally from your downloaded dump — no network call.");
        return `<div class="card">
          <h4>${esc(d.title)} <span class="muted" style="font-weight:normal">(${esc(d.wiki)})</span></h4>
          <div class="muted small" title="${esc(ooSaidText(d, "method"))}">${meta}</div>
          ${toggle}
          <div class="card-caveat" style="margin-top:4px">${esc(note)}</div>
          <pre style="max-height:420px;overflow:auto;white-space:pre-wrap;margin-top:6px">${esc(view === "plain" ? plain : d.wikitext)}</pre>
        </div>`;
      });
    }

    // -- Full-text search over downloaded dump BODIES (local, zero network) --- //
    // Unlike "Read a page" (titles only), this searches page CONTENT that a prior
    // index build swept. The index is a disposable side-file beside the dumps
    // (rebuildable, excluded from backups). An edition must be indexed first; a hit
    // opens in the local dump reader above (a snapshot as of the dump date). Reuses
    // GET /api/wiki/dumps/fts-search + /api/wiki/dumps/index (status/build/cancel/clear).
    let _dumpFtsPoll = null;
    let _dumpIdxLast = null;   // row 372(b): the last index status drawn, redrawn on a language switch
    async function loadDumpIndexStatus() {
      const box = $("dumpfts-index"); if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const d = await api("/api/wiki/dumps/index");
        _renderDumpIndexStatus(d);
        // Keep polling while a build runs so progress + the indexed list update on
        // their own; stop as soon as it settles (one interval at a time).
        if (d.build && d.build.state === "running") {
          if (!_dumpFtsPoll) _dumpFtsPoll = setInterval(loadDumpIndexStatus, 2500);
        } else if (_dumpFtsPoll) { clearInterval(_dumpFtsPoll); _dumpFtsPoll = null; }
      } catch (e) {
        _dumpIdxLast = null;   // the listener's repaint must not draw the last status over this line
        ooLive(box, () => t("Full-text index status unavailable."));
      }
    }
    function _renderDumpIndexStatus(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("dumpfts-index"); if (!box) return;
      _dumpIdxLast = d;
      const eds = d.editions || [];
      // Build-edition select = editions with a downloaded multistream dump (the
      // readable set loadReadableDumps() already populated in #dumpread-wiki).
      const bsel = $("dumpfts-build-wiki");
      if (bsel) {
        const rsel = $("dumpread-wiki");
        const readable = rsel ? [...rsel.options].map(o => o.value).filter(Boolean) : [];
        const cur = bsel.value;
        bsel.innerHTML = readable.length
          ? readable.map(w => `<option value="${esc(w)}">${esc(w)}</option>`).join("")
          : `<option value="">—</option>`;
        if (cur && readable.includes(cur)) bsel.value = cur;
      }
      // Search-edition filter = indexed editions + an "all indexed" option.
      const wsel = $("dumpfts-wiki");
      if (wsel) {
        const cur = wsel.value;
        wsel.innerHTML = `<option value="">${esc(t("all indexed"))}</option>`
          + eds.map(e => `<option value="${esc(e.wiki)}">${esc(e.wiki)}</option>`).join("");
        if (cur && eds.some(e => e.wiki === cur)) wsel.value = cur;
      }
      const b = d.build || {};
      let buildLine = "";
      if (b.state === "running") buildLine = `<span class="pill">${esc(t("indexing"))} ${esc(b.wiki || "")} · ${esc(_dumpPages(b.pages || 0))}</span>`;
      else if (b.state === "error") buildLine = `<span class="pill err">${esc(t("index build failed"))}${b.error ? ": " + esc(b.error) : ""}</span>`;
      else if (b.state === "cancelled") buildLine = `<span class="pill warn">${esc(t("index build cancelled"))}</span>`;
      const coverage = eds.length
        ? eds.map(e => `${esc(e.wiki)} (${esc(_dumpPages(e.pages || 0))})`).join(" · ")
        : esc(t("No editions indexed yet — pick one above and Build index."));
      box.innerHTML = `${buildLine ? buildLine + " " : ""}<span>${coverage}</span>`;
    }
    async function dumpFtsBuild() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const wiki = (($("dumpfts-build-wiki") || {}).value || "").trim();
      if (!wiki) { toast(t("Pick a downloaded edition to index."), "err"); return; }
      try {
        await api("/api/wiki/dumps/index", {method:"POST", body: JSON.stringify({wiki})});
        toast(t("Building the full-text index…"));
        loadDumpIndexStatus();
      } catch (e) { toast(e.message, "err"); }   // 409 already running / 404 no dump — surfaced honestly
    }
    async function dumpFtsCancel() {
      try { await api("/api/wiki/dumps/index/cancel", {method:"POST"}); loadDumpIndexStatus(); }
      catch (e) { toast(e.message, "err"); }
    }
    async function dumpFtsClear() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const wiki = (($("dumpfts-wiki") || {}).value || "").trim();   // "" = all editions
      const which = wiki || t("all editions");
      if (!confirm(t("Clear the full-text index for {w}? It is rebuildable from the local dump.").replace("{w}", () => which))) return;
      try {
        await api("/api/wiki/dumps/index" + (wiki ? "?wiki=" + encodeURIComponent(wiki) : ""), {method:"DELETE"});
        toast(t("Index cleared.")); loadDumpIndexStatus();
        // Emptied without writing text (row 372(b)): nothing translated is left to freeze.
        const out = $("dumpfts-out"); if (out) out.replaceChildren();
      } catch (e) { toast(e.message, "err"); }
    }
    async function dumpFtsSearch() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const q = (($("dumpfts-q") || {}).value || "").trim();
      const wiki = (($("dumpfts-wiki") || {}).value || "").trim();
      const out = $("dumpfts-out"); if (!out) return;
      if (!q) { ooLiveHtml(out, () => `<div style="color:var(--err)">${esc(t("Enter a full-text query."))}</div>`); return; }
      ooLive(out, () => t("Loading…"));
      try {
        const url = "/api/wiki/dumps/fts-search?q=" + encodeURIComponent(q)
          + (wiki ? "&wiki=" + encodeURIComponent(wiki) : "") + "&limit=30";
        const d = await api(url);
        const items = d.items || [];
        if (!items.length) {
          const reason = d.reason;
          ooLiveHtml(out, () => `<div>${esc(reason === "no-index"
            ? t("No full-text index yet — pick a downloaded edition above and Build index first.")
            : reason === "search-error"
              ? t("The query could not be parsed — try plain words or AND/OR/NOT.")
              : reason === "exclusions-only"
                ? t("This query is made only of exclusions (NOT … or -word), so it names nothing to look for. Add a word to find.")
                : (reason === "exclusion-shape" || reason === "query-too-complex") && d.detail
                  ? t(d.detail)
              : t("No matches in your indexed dump bodies."))}</div>`);
          return;
        }
        const rows = items.map(it => {
          const link = `<a href="#" data-on-click="dumpFtsOpen(${esc(JSON.stringify(it.wiki))},${esc(JSON.stringify(it.title))});return false">${esc(it.title)}</a>`;
          const snip = it.snippet ? `<div class="muted small">${esc(it.snippet)}</div>` : "";
          return `<li>${link} <span class="muted">(${esc(it.wiki)})</span>${snip}</li>`;
        }).join("");
        out.innerHTML = `<div class="card"><div class="muted small">${esc(d.note || "")}</div><ul>${rows}</ul></div>`;
      } catch (e) { out.innerHTML = `<div style="color:var(--err)">${esc(e.message)}</div>`; }
    }
    // Open a full-text hit in the LOCAL dump reader above (invariant #6: local first) —
    // set the reader's edition + title and render its wikitext inline, then scroll to it.
    function dumpFtsOpen(wiki, title) {
      const sel = $("dumpread-wiki");
      if (sel && ![...sel.options].some(o => o.value === wiki)) {
        const o = document.createElement("option"); o.value = wiki; o.textContent = wiki; sel.appendChild(o);
      }
      if (sel) sel.value = wiki;
      const ti = $("dumpread-title"); if (ti) ti.value = title;
      dumpReadPage();
      const box = $("dumpread-out"); if (box && box.scrollIntoView) box.scrollIntoView({behavior:"smooth", block:"nearest"});
    }

    async function loadWikiPages() {
      try {
        const d = await api("/api/wiki/pages");
        const t = $("wiki-pages");
        t.innerHTML = "<tr><th>Edition</th><th>Title</th><th>Watchlist</th><th>Checked</th><th>Edits</th><th>Flagged</th><th><span class='sr-only'>Actions</span></th></tr>" +
          (d.pages.length ? d.pages.map(p => `<tr>
            <td><strong>${esc(p.wiki)}</strong></td>
            <td>${esc(p.title)}${p.missing
                ? ' <span class="pill err" title="The wiki reports no page with this exact title — check the spelling, or paste the article URL.">page not found</span>'
                : ""}${(p.wiki_categories || []).slice(0, 3).map(c =>
                  ` <span class="pill" style="font-size:10px">${esc(c)}</span>`).join("")}</td>
            <td class="muted">${esc(p.category||"")}</td>
            <td class="muted" style="font-size:12px">${p.last_checked_at?esc(p.last_checked_at.slice(0,16).replace("T"," ")):"never"}</td>
            <td>${p.revisions}</td><td class="muted">${p.flagged}</td>
            <td style="white-space:nowrap">
              <button class="tiny secondary" data-on-click="openWikiTC(${p.id}, ${esc(JSON.stringify(p.title))}, ${esc(JSON.stringify(p.wiki))})" title="See this page's tracked revision history — the stored edits, newest first, with each diff.">Tracked changes</button>
              <button class="tiny secondary" data-on-click="trackWikiPage(${p.id})">Track</button>
              <button class="tiny danger" data-on-click="deleteWikiPage(${p.id}, ${esc(JSON.stringify(p.title))})">Delete</button>
            </td></tr>`).join("")
            : `<tr><td colspan="7" class="muted">No watched pages yet. Add one above.</td></tr>`);
      } catch (e) { toast(_failMsg("Wiki pages: {error}", e), "err"); }
    }

    async function addWikiPage() {
      const body = { wiki: $("wiki-lang").value.trim() || "en", title: $("wiki-title").value.trim(),
                     category: $("wiki-cat").value.trim() || null };
      if (!body.title) { toast("Enter an article title.", "err"); return; }
      if (!await ensureOnline(((window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x))("Add a watched Wikipedia page (fetches its current revision)"))) return;
      try { await api("/api/wiki/pages", {method:"POST", body: JSON.stringify(body)});
        toast("Page added to watchlist."); $("wiki-title").value=""; loadWikiPages(); loadWiki(); }
      catch (e) { toast(_failMsg("Add failed: {error}", e), "err"); }
    }

    async function deleteWikiPage(id, title) {
      if (!confirm(`Stop watching "${title}"? Its stored revisions are removed.`)) return;
      try { await api("/api/wiki/pages/"+id+"?confirm=true", {method:"DELETE"}); toast("Removed."); loadWiki(); }
      catch (e) { toast(_failMsg("Delete failed: {error}", e), "err"); }
    }

    const _ores = () => $("wiki-ores").checked ? "true" : "false";

    async function trackWikiPage(id) {
      toast("Fetching revisions… (ethical: UA + maxlag + rate-limited)");
      try {
        const r = await api(`/api/wiki/pages/${id}/track?ores=${_ores()}`, {method:"POST"});
        toast(r.baseline ? "Baseline captured." : `Stored ${r.new} new edit(s), ${r.flagged} flagged.`);
        loadWiki();
      } catch (e) { toast(_failMsg("Track failed: {error}", e), "err"); }
    }

    async function trackWikiNow() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      // Row 372(b): the progress line is drawn live (ooLive), so a language switch redraws it from what it holds.
      const wp = $("wiki-progress");
      ooLive(wp, () => t("Tracking watched pages…"));
      try {
        const r = await api(`/api/wiki/track-now?ores=${_ores()}`, {method:"POST"});
        const off = r.skipped_offline || 0;     // pages the kill switch refused: not "0 new edits" (invariant #14e's corollary)
        // R772(a): the transport changed during the batch, and it stopped there rather than going on over the new one.
        const moved = !r.stopped_by ? ""
          : " " + (r.stopped_by === "settings"
            ? t("Stopped: the safety settings could not be read during tracking, so nothing more was fetched. Click Track now again once they can be read.")
            : t("Stopped: the transport changed during tracking. Click Track now again to go on over the transport now in force."));
        if (off && !r.pages) {
          ooLive(wp, () => t("Airplane mode is on: nothing was fetched. Click the plane in the top bar to go online, then try again."));
          toast(t("Airplane mode is on: nothing was fetched. Click the plane in the top bar to go online, then try again."), "warn"); loadWiki(); return;
        }
        ooLive(wp, () => `${r.pages} page(s): ${r.new_revisions} new edit(s), ${r.flagged} flagged.`
          + (off ? " " + ((window.OOI18N && OOI18N.tf) ? OOI18N.tf("{n} not fetched (airplane mode)", {n: off}) : off + " not fetched (airplane mode)") : "")
          + (!r.stopped_by ? "" : " " + (r.stopped_by === "settings"
            ? t("Stopped: the safety settings could not be read during tracking, so nothing more was fetched. Click Track now again once they can be read.")
            : t("Stopped: the transport changed during tracking. Click Track now again to go on over the transport now in force."))));
        if (moved) { toast(moved.trim(), "warn"); loadWiki(); return; }
        toast("Tracking complete."); loadWiki();
      } catch (e) { ooLive(wp, () => ""); toast(_failMsg("Track now failed: {error}", e), "err"); }
    }

    // Q717 = a's approximate label. ORES is a third party's machine-learning model
    // giving a PROBABILITY, and this app publishes no scores of its own -- so the
    // number is marked approximate on the visible surface and the hover names whose
    // model it is and what it does not mean. Never a verdict, never a ranking, and
    // never folded with anything else.
    function _oresCell(value) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const why = t9("A probability from Wikimedia's own edit-quality model, not a measurement of this edit and not a judgement by this app. Optional, and off unless you asked for it.");
      return '<span title="' + esc(why) + '">≈ ' + esc(value.toFixed(2)) + '</span>';
    }

    async function loadWikiChanges() {
      const flagged = $("wiki-flagged-only").checked ? "true" : "false";
      const w = $("wiki-filter-lang").value.trim();
      try {
        const d = await api(`/api/wiki/changes?flagged_only=${flagged}&limit=80` + (w?"&wiki="+encodeURIComponent(w):""));
        const t = $("wiki-changes");
        t.innerHTML = "<tr><th>When</th><th>Edition · Page</th><th>Editor</th><th>Δ bytes</th><th>Reasons</th><th>ORES</th><th><span class='sr-only'>Actions</span></th></tr>" +
          (d.changes.length ? d.changes.map(c => `<tr>
            <td class="muted" style="font-size:12px">${c.timestamp?esc(c.timestamp.slice(0,16).replace("T"," ")):"—"}</td>
            <td><strong>${esc(c.wiki)}</strong> · ${esc(c.title)}</td>
            <td class="muted">${esc(c.editor||"—")}${c.editor_anon?' <span class="pill warn">anon</span>':''}</td>
            <td class="${(c.delta_bytes||0)<0?'':''}" style="color:${(c.delta_bytes||0)<0?'var(--err)':'var(--ok)'}">${c.delta_bytes==null?'—':ooLtrIsolate((c.delta_bytes>0?'+':'')+c.delta_bytes)}</td>
            <td>${(c.flag_reasons||[]).map(r=>`<span class="pill warn">${esc(r)}</span>`).join(" ")}</td>
            <td class="muted">${c.ores_damaging!=null?_oresCell(c.ores_damaging):'—'}</td>
            <td style="white-space:nowrap">
              <button class="tiny secondary" data-on-click="viewWikiDiff(${c.id})">Diff</button>
              <a class="tiny" href="${esc(c.diff_url)}" target="_blank" rel="noopener">live</a></td></tr>`).join("")
            : `<tr><td colspan="7" class="muted">No changes yet. Add pages and press “Track now”.</td></tr>`);
      } catch (e) { toast(_failMsg("Wiki changes: {error}", e), "err"); }
    }

    async function viewWikiDiff(id) {
      const el = $("wiki-diff");
      el.innerHTML = '<div class="muted">Loading diff…</div>';
      try {
        const d = await api("/api/wiki/revisions/"+id);
        const lines = (d.diff||"(no stored diff)").split("\n").map(l => {
          const cls = l.startsWith("+") ? "ok" : l.startsWith("-") ? "err" : "muted";
          return `<div style="color:var(--${cls});white-space:pre-wrap;font-size:13px">${esc(l)}</div>`;
        }).join("");
        el.innerHTML = `<div class="note" style="max-width:none">
          <div class="muted" style="font-size:12px;margin-bottom:6px">${esc(d.wiki)} · ${esc(d.title)} · rev ${d.revid}
            · <a href="${esc(d.diff_url)}" target="_blank" rel="noopener">view on Wikipedia</a></div>${lines}</div>`;
      } catch (e) { el.innerHTML=""; toast(_failMsg("Diff: {error}", e), "err"); }
    }

    // --- Wikipedia tracked-changes view (wave 5) --------------------------- //
    // The per-page tracked revision history the "tracked-changes tab" ruling asks
    // for (Wikipedia-as-a-living-source). Reads GET /api/wiki/pages/{id}/revisions —
    // the STORED tracked slice (newest first): each revision's compact +added/-removed
    // diff captured at track time (truncated per side, NOT a live re-diff), the
    // editor/comment metadata, and a "full text stored" marker for revisions whose
    // exact text is on this machine. Honest window (showing N of M) + a VISIBLE caveat
    // mirroring the endpoint method; the flagged-only toggle reuses the endpoint param.
    // Counts only, no score; all strings flow through the i18n engine.
    let _wikiTc = { id: null, title: "", wiki: "" };
    // The view was a dialog; it is the Wikipedia panel of Living sources now (Q1016,
    // S04-08's S6), so opening it means going there -- through the tab's own subtab
    // component (invariant #18), never by toggling the panel behind its back.
    function openWikiTC(id, title, wiki) {
      _wikiTc = { id: id, title: title || "", wiki: wiki || "" };
      // A tab opened for the first time starts on _livingView; one already open is
      // moved with select(). Doing both would load the panel twice.
      const opened = typeof _livingSubtabs !== "undefined" && !!_livingSubtabs;
      // Already ON the Wikipedia panel (a click on a tracked page under "Pages you track"):
      // nothing to switch, so nothing is reloaded. select() re-reads the whole panel, and
      // that rebuilt the stream and collapsed the diff the reader had open beside it
      // (2026-09-27 re-walk O-6). Opening one view does not reset another.
      const tabEl = $("tab-living");
      const showing = opened && typeof _livingView !== "undefined" && _livingView === "wiki"
        && !!tabEl && tabEl.classList.contains("active");
      if (typeof _livingView !== "undefined") _livingView = "wiki";
      if (!showing) showTab("living");
      if (opened && !showing) _livingSubtabs.select("wiki");
      const ttl = $("wiki-tc-title");
      if (ttl) ttl.textContent = (_wikiTc.wiki ? _wikiTc.wiki + " · " : "") + _wikiTc.title;
      const fo = $("wiki-tc-flagged"); if (fo) fo.checked = false;
      const sec = $("wiki-tc");
      if (sec && typeof sec.scrollIntoView === "function") sec.scrollIntoView({ block: "start" });
      loadWikiTC();
      // The ONE version reader beside the history (S05-07 S1, Q918's note).
      if (typeof livingMountWikiVersions === "function") livingMountWikiVersions(id);
    }

    function _wikiRevRow(r, t) {
      const ts = r.timestamp ? esc(r.timestamp.slice(0, 16).replace("T", " ")) : "—";
      const editor = esc(r.editor || "—");
      const pills = [];
      if (r.editor_anon) pills.push(`<span class="pill warn">${esc(t("anon"))}</span>`);
      if (r.minor) pills.push(`<span class="pill">${esc(t("minor"))}</span>`);
      if (r.bot) pills.push(`<span class="pill">${esc(t("bot"))}</span>`);
      if (r.has_full_text) pills.push(`<span class="pill ok" title="${esc(t("The exact text of this revision is stored on this machine."))}">${esc(t("full text stored"))}</span>`);
      const pill = pills.length ? " " + pills.join(" ") : "";
      const delta = (r.delta_bytes == null) ? "" :
        `<span style="color:${r.delta_bytes < 0 ? 'var(--err)' : 'var(--ok)'};direction:ltr;unicode-bidi:isolate">${r.delta_bytes > 0 ? '+' : ''}${r.delta_bytes}</span>`;
      const reasons = (r.flag_reasons || []).filter(Boolean)
        .map(x => `<span class="pill warn">${esc(x)}</span>`).join(" ");
      const comment = r.comment ? `<div class="muted" style="font-size:12px;margin-top:2px">${esc(r.comment)}</div>` : "";
      const raw = (r.diff || "").trim();
      // Each diff line is the stored +added / -removed summary (same format the
      // changes-feed diff uses); context/other lines render muted. Never a live re-diff.
      const diff = raw
        ? raw.split("\n").map(l => {
            const cls = l.charAt(0) === "+" ? "ok" : l.charAt(0) === "-" ? "err" : "muted";
            // Direction from the line's own text: in the Arabic UI "+An added line" was
            // drawn "An added line+" (seen in the S04-08 S6 walk).
            return `<div style="color:var(--${cls});white-space:pre-wrap;font-size:12px;unicode-bidi:plaintext">${esc(l)}</div>`;
          }).join("")
        : `<div class="muted" style="font-size:12px">${esc(t("No stored diff (no parent, or tracked without diffs)."))}</div>`;
      return `<div style="padding:8px 0;border-bottom:1px solid var(--border)">
        <div style="display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div><span class="muted" style="font-size:12px">${ts}</span> · <strong>${editor}</strong>${pill}</div>
          <div>${delta}</div></div>
        ${reasons ? `<div style="margin-top:3px">${reasons}</div>` : ""}
        ${comment}
        <div style="margin-top:6px">${diff}</div></div>`;
    }

    async function loadWikiTC() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const body = $("wiki-tc-body"), meth = $("wiki-tc-method");
      if (!body || _wikiTc.id == null) return;
      const flaggedEl = $("wiki-tc-flagged");
      const flagged = (flaggedEl && flaggedEl.checked) ? "true" : "false";
      // Row 372(b): the status lines are drawn live; the history drawn over them lets the body go.
      ooLiveHtml(body, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      if (meth) meth.textContent = "";
      _wikiTcLast = null;
      try {
        const id = _wikiTc.id;
        const d = await api(`/api/wiki/pages/${_wikiTc.id}/revisions?limit=50&flagged_only=${flagged}&include_diff=true`);
        // A caller that knew the page named it; the ?wikitc= deep link from the
        // article reader knows only the id, so the header is filled from the
        // endpoint's OWN answer rather than left blank or guessed.
        if (!_wikiTc.title && d.page && d.page.title) {
          _wikiTc.title = d.page.title; _wikiTc.wiki = d.page.wiki || "";
          const ttl2 = $("wiki-tc-title");
          if (ttl2) ttl2.textContent = (_wikiTc.wiki ? _wikiTc.wiki + " · " : "") + _wikiTc.title;
        }
        _wikiTcLast = { id, flagged, d };
        _renderWikiTC(d, flagged);
      } catch (e) {
        // Additive surface — degrade quietly, never throw.
        const why = e.message;
        ooLiveHtml(body, () => `<div class="muted">${esc(ooLabelText(t("Could not load"), why))}</div>`);
      }
    }

    // The last tracked-history payload, so a language switch redraws the page's history
    // from what it holds rather than asking again (2026-09-27 re-walk O-3).
    let _wikiTcLast = null;   // {id, flagged, d}
    function repaintWikiTCFromCache() {
      if (_wikiTcLast && _wikiTcLast.id === _wikiTc.id) _renderWikiTC(_wikiTcLast.d, _wikiTcLast.flagged);
    }
    function _renderWikiTC(d, flagged) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const body = $("wiki-tc-body"), meth = $("wiki-tc-method");
      if (!body) return;
      const revs = d.revisions || [];
      if (!revs.length) {
        // Honest empty state (flagged-aware), never a blank pane.
        body.innerHTML = `<div class="muted">${esc(t(flagged === "true"
          ? "No flagged tracked revisions stored for this page yet."
          : "No tracked revisions stored for this page yet."))}</div>`;
      } else {
        // Honest window: showing `count` of `total` — the endpoint discloses it is a slice.
        // ONE keyed frame with grouped numbers (R14), not "Showing" + a bare fraction +
        // an English noun.
        const cap = `<div class="muted" style="margin-bottom:8px">${esc(_mapTf("Showing {n} of {total} tracked revisions", { n: fmtNum(d.count || 0, 0), total: fmtNum(d.total || 0, 0) }))}</div>`;
        body.innerHTML = cap + revs.map(r => _wikiRevRow(r, t)).join("");
      }
      // VISIBLE caveat (keyed ×12) mirroring the endpoint's method — never hidden.
      if (meth) meth.textContent = t("The tracked slice of edits stored on this machine, newest first — not necessarily every historical revision. Each diff is the compact added / removed summary captured when the edit was tracked (truncated per side), not a live re-diff. Counts only, no score.");
    }

    // --- Search-tab time-range control (ooTimeScope reuse) ----------------- //
    // There is no lightweight corpus-span endpoint exposed to the chrome, so the
    // absolute bounds default to [today-5y, today] (a sensible bounded range).
    // The SELECTED window defaults to the WHOLE span (min..max) so a fresh search
    // excludes nothing; searchTimeScopeParams only forwards a bound the user has
    // narrowed off min/max. Built once on first Search-tab open (idempotent).
