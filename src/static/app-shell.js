/* app-shell.js — navigation shell, look, keys, palette

   Tab navigation (TAB_LOADERS, showTab, the relocated subtab strip), UI preferences
   (themes, accents, density, typeface), keybindings, the Settings category switch and
   its Advanced foldouts, the drawer, and the command palette / omnibar.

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
    const NAV = [
      {id:"home",     label:"Home",               grp:"Investigate"},
      {id:"feed",     label:"Feed",               grp:"Investigate"},
      {id:"explore",  label:"Explore",            grp:"Investigate"},   // Search + the analysis, one page (R47)
      {id:"insights", label:"Insights",           grp:"Investigate"},
      {id:"observatory", label:"Observatory",     grp:"Investigate"},
      {id:"timemap",  label:"World map",          grp:"Investigate"},
      {id:"wiki",     label:"Wikipedia",          grp:"Investigate"},
      {id:"law",      label:"Governments",        grp:"Investigate"},
      {id:"agenda",   label:"Agenda",             grp:"Investigate"},
      {id:"climate",  label:"Climate",            grp:"Investigate"},   // six published climate and Earth records (R661)
      {id:"indices",  label:"Indices",            grp:"Investigate"},
      {id:"markets",  label:"Commodities",        grp:"Investigate"},
      {id:"ingest",   label:"Collect",            grp:"Collect"},
      {id:"sources",  label:"Sources",            grp:"Collect"},
      {id:"living",   label:"Living sources",     grp:"Investigate"},
      {id:"claim",    label:"Claim workspace",    grp:"Investigate"},   // off the sidebar (S05-11 S1; R66)
      {id:"library",  label:"Library",            grp:"Collect"},
      {id:"custody",  label:"Evidence & custody", grp:"Trust"},
      {id:"integrity",label:"Source integrity",   grp:"Trust"},
      // Settings is NOT a menu item (maintainer-ruled 2026-06-10: the top-bar
      // gear button is the single entry; a duplicate menu row was confusing).
      // Help is ALSO not a sidebar item (maintainer-ruled 2026-06-15: the top-bar
      // "?" icon is sufficient). Both stay registered/LOCKED so deep-links, the
      // command palette and the top-bar buttons keep working.
      {id:"help",     label:"Help & docs",        grp:"System"},
    ];
    // Always-available tools can't be hidden, so the user can never lock themselves out.
    const LOCKED = new Set(["home","settings","help"]);

    // -- Tab navigation ----------------------------------------------------- //
    // Every entry is an ARROW, never a bare function reference. A bare reference is
    // evaluated when this object literal is BUILT, so it depends on the loader having
    // been hoisted -- which holds only while the whole UI engine is one script. The
    // arrow defers the lookup to the click, so load order stops mattering. This is the
    // shape _ADV_LOADERS, _LIB_VIEW_LOADERS, LIVE and this table's own `library:` entry
    // already use; the twelve bare references here were the only construct in the file
    // that reached forward across the module split (measured: 12 forward refs, all here,
    // and zero TDZ references anywhere -- docs/design/APPJS_DECOMPOSITION_2026-08-20.md).
    // A Map, not a plain object: showTab looks a loader up by the URL hash, and a
    // Map.get cannot resolve a name such as "constructor" through Object's prototype
    // (CodeQL js/unvalidated-dynamic-method-call, flagged on PR #1191).
    const TAB_LOADERS = new Map(Object.entries({
      home: () => loadHome(),
      feed: () => { _wireFeed(); },   // rulings 13/40: the corpus as a reading surface
      explore: () => buildSearchTimeScope(),   // mount the search's ooTimeScope date-range control once
      climate: () => loadClimate(),   // the Climate tab (R661; 0.6 gate row A)
      indices: () => loadIndices(),
      markets: () => loadMarkets(),
      insights: () => loadInsights(),
      observatory: () => loadObservatory(),   // the night-sky lens over the same corpus (design 2026-07-18)
      timemap: () => loadOoMapCoverage(),   // slice 5b: the Map tab is now the unified ooMap (the temporal map was folded in + retired)
      law: () => loadGovernments(),   // Governments tab (Countries · Map · Law subtabs)
      agenda: () => loadAgenda(),
      claim: () => _claimWire(),   // the Claim Workspace (gate row K, S05-11 S1)
      living: () => loadLiving(),   // Living sources: Wikipedia · Law · Maps (Q1016, S04-08 S6)
      library: () => { _wireLibraryViews(); },  // per-view lazy loaders (2026-08-01 ruling 9); stats ride the live poller (startLive)
      custody: () => loadCustody(),
      integrity: () => loadIntegrity(),
      settings: () => loadSettings(),
      help: () => loadDocs(),
    }));
    const _loaded = new Set();

    // Facet subtabs live JUST UNDER the status bar (maintainer 2026-06-20): each tab's
    // ooSubtabs nav is relocated into #subtab-strip the first time the tab is shown —
    // moving the DOM node preserves its listeners + active state — then only the active
    // tab's nav is displayed. Tabs without facet subtabs hide the strip.
    const _SUBTAB_NAV = {
      explore: "an-subtabs", insights: "ins-subtabs", settings: "set-subtabs",
      agenda: "agenda-views", indices: "indices-cats", markets: "commodities-cats",
      law: "gov-subtabs",   // Governments: Countries · Map · Law
      timemap: "oomap-lenses",   // World map: Coverage · Stories · Places · Server IPs (field-test Item 6)
      living: "living-subtabs",  // Living sources: Wikipedia · Law · Maps
      climate: "climate-subtabs",  // Climate: one subtab per dataset (R661)
      library: "library-views",  // Library: Overview · Activity · Tracked · Database & storage · World coverage
    };
    function _relocateSubtabs(name) {
      const strip = $("subtab-strip"); if (!strip) return;
      const id = _SUBTAB_NAV[name];
      if (id) { const nav = $(id); if (nav && nav.parentNode !== strip) strip.appendChild(nav); }
      let any = false;
      Array.prototype.forEach.call(strip.children, (ch) => {
        const on = !!id && ch.id === id;
        ch.style.display = on ? "" : "none";
        if (on) any = true;
      });
      strip.hidden = !any;
    }
    // R830 (row 408 PR 3b) and R832: the articles every figure of a tab leaves out for a reason that will pass, said ONCE per
    // tab at its top, so a copy or an enlarged view of the tab carries it: imported articles the junk screening has not reached
    // ("N articles not screened yet") and those the re-index has not reached ("N articles not analysed yet"). Home says the
    // same inside its status strip, Explore says it per figure ("N of these results not counted yet"). Nothing at 0, and a
    // count the server could not read draws nothing rather than a 0.
    // (Not the Timemap: its signals are curated anchors, never counts of your articles.)
    const OO_NOT_COUNTED_TABS = ["insights", "observatory", "library", "agenda", "claim"];
    function ooNotCountedHover(kind) {
      const T = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      return kind === "analysed"
        ? T("Imported articles the re-index has not finished yet. They are readable and searchable, but some or all of their keywords, dates, places and people may not be there yet, so the analyses may leave them out or count them only in part until it does.")
        : T("Imported articles the junk screening has not reached yet. They are readable and searchable, but the counts, trends and cards leave them out until they are screened, which happens in the background after an import.");
    }
    async function ooNotCountedTabLine(name) {
      if (OO_NOT_COUNTED_TABS.indexOf(name) < 0) return;
      const page = document.getElementById("tab-" + name);
      if (!page) return;
      let s = null;
      try { s = await api("/api/database/stats", {polled: true}); } catch (_e) { return; }
      const nc = (s && s.not_counted) || {};
      const i18n = window.OOI18N || null;
      const F = (i18n && i18n.tf) ? i18n.tf
        : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const num = (n) => (typeof fmtNum === "function") ? fmtNum(n, 0) : String(n);
      const parts = [], hovers = [];
      // The Library's figures are status totals over every stored article (R831(2)), so its line is a
      // breakdown of what they hold, as on Home, never a "left out".
      const status = name === "library";
      const all = s && s.counts && typeof s.counts.articles === "number" ? s.counts.articles : null;
      if (status && all == null) return;   // a breakdown with no total to break down says nothing
      if (status && typeof nc.quarantined === "number" && nc.quarantined > 0)
        parts.push(F("of which quarantined: {n}", {n: num(nc.quarantined)}));
      if (typeof nc.not_screened === "number" && nc.not_screened > 0) {
        parts.push(F(status ? "of which not screened yet: {n}" : "{n} articles not screened yet", {n: num(nc.not_screened)}));
        hovers.push(ooNotCountedHover("screened"));
      }
      if (typeof nc.not_analysed === "number" && nc.not_analysed > 0) {
        parts.push(F(status ? "of which not analysed yet: {n}" : "{n} articles not analysed yet", {n: num(nc.not_analysed)}));
        hovers.push(ooNotCountedHover("analysed"));
      }
      let el = page.querySelector(":scope > .oo-not-counted");
      if (!parts.length) { if (el) el.remove(); return; }
      if (!el) {
        el = document.createElement("div");
        el.className = "hint oo-not-counted";
        el.setAttribute("data-i18n-dyn", "");
        page.insertBefore(el, page.firstChild);
      }
      el.textContent = (status ? F("{n} articles", {n: num(all)}) + " · " : "") + parts.join(" · ");
      el.title = hovers.join(" ");
    }
    // Row 1082 (R1040): the pages whose figures are built (at least in part) from the main part of the library alone. While
    // the library is stored in several parts each shows one plain note at its top, with how many articles are left out.
    // Explore and the Library read every part (row 409 stage 4f) and show no note.
    const _PARTS_NOTE_TABS = new Set(["home", "feed", "insights", "observatory", "timemap", "agenda", "claim", "integrity"]);
    let _partsInfo = null, _partsAt = 0;
    async function _partsNote(name) {
      const page = document.getElementById("tab-" + name);
      if (!page || !_PARTS_NOTE_TABS.has(name)) return;
      if (Date.now() - _partsAt > 60000) {
        _partsAt = Date.now();
        try { _partsInfo = await api("/api/database/parts-note", {polled: true}); } catch (_e) { _partsInfo = null; }
      }
      let el = page.querySelector(":scope > .parts-note");
      if (!_partsInfo || !_partsInfo.split) { if (el) el.hidden = true; return; }
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (!el) {
        el = document.createElement("p");
        el.className = "parts-note card-caveat";
        el.setAttribute("role", "note");
        el.setAttribute("data-i18n-dyn", "");
        page.prepend(el);
      }
      const n = _partsInfo.articles_in_parts;
      el.textContent = (n === null || n === undefined)
        ? t("Some figures here count only the main part of your library: articles in its other parts are not included yet.")
        : tf("Some figures here count only the main part of your library: {n} articles in its other parts are not included yet.",
             { n: (typeof fmtNum === "function") ? fmtNum(Number(n), 0) : String(n) });
      el.hidden = false;
    }
    // A language switch repaints every parts note already shown (from the cached reply, no new request within the minute).
    document.addEventListener("oo:langchange", () => {
      for (const name of _PARTS_NOTE_TABS) {
        const page = document.getElementById("tab-" + name);
        if (page && page.querySelector(":scope > .parts-note")) _partsNote(name);
      }
    });

    function showTab(name, push = true) {
      if (name === "database") name = "library";  // legacy #database deep-links
      // Search and the analysis are one page, Explore (R47): every older entry point --
      // the omnibar, the palette, a Lead, a keyword, a #search or #analyze link -- lands
      // on it. The two ids stay as the page's parts, so the render code is unchanged.
      if (name === "search" || name === "analyze") name = "explore";
      if (name === "ingest") {  // Collect moved into Settings → Advanced → Collection
        showTab("settings", push);
        _openAdvanced("collect");
        return;
      }
      if (name === "sources") {  // Sources moved into Settings → Advanced → Sources
        showTab("settings", push);
        _openAdvanced("sources");
        return;
      }
      if (name === "models") {  // Settings → AI, the task manager's AI pill links here (row 164)
        showTab("settings", push);
        try { _setSubtabs.select("models"); } catch (e) { showSetCat("models"); }
        return;
      }
      if (name === "wiki") {  // Wikipedia moved into Settings → Wikipedia (content-first §6)
        showTab("settings", push);
        try { _setSubtabs.select("wikipedia"); } catch (e) { showSetCat("wikipedia"); }
        return;
      }
      if (!document.getElementById("tab-" + name)) name = "home";
      document.querySelectorAll(".nav-item[data-tab]").forEach(b => {
        const on = b.dataset.tab === name;
        b.classList.toggle("active", on);
        if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
      });
      document.querySelectorAll(".tab-page").forEach(p =>
        p.classList.toggle("active", p.id === "tab-" + name));
      _relocateSubtabs(name);   // move this tab's facet subtabs into the top strip (under the status bar)
      _partsNote(name);         // row 1082: a page whose figures read the main part alone says so when the library is split
      // S3.1 (c): a tab's own loader and its live poller overlap for home,
      // insights and library -- `insights` is literally the SAME function in
      // both maps -- so the first open of those tabs issued every request twice
      // (Home: stats, scheduler status, briefing, trends and alerts, the last
      // being the 23.7 s convergence scan). The loader runs once per page load;
      // the live poller ticks immediately on EVERY showTab. When the loader has
      // just run, its leading tick is the duplicate, so skip that one -- the
      // interval is untouched, so live data is never delayed by more than the
      // loader it would have duplicated.
      let justLoaded = false;
      const loader = TAB_LOADERS.get(name);
      if (typeof loader === "function" && !_loaded.has(name)) {
        _loaded.add(name);
        loader();
        justLoaded = true;
      }
      // THEME-3: opening Analysis hydrates the restored active tab the first time (the
      // strip is restored at boot; the active tab's data loads lazily here), or shows
      // the launcher empty state when there are no tabs.
      if (name === "explore") _advInit();   // the advanced-search builder, wired once (S05-01)
      // The server's bulk summary & translation queue (R600's second PR): what runs or waits with or without this tab.
      if (name === "explore" && typeof _bulkRefresh === "function") _bulkRefresh();
      if (name === "explore" && !_anHydrated) {
        _anHydrated = true;
        _anFillLangSelect();   // populate the Advanced language <select> (flags + names)
        const tb = _anActiveId ? _anTabs.find(x => x.id === _anActiveId) : null;
        if (tb) { _anRenderStrip(); _anApplySeed(tb); }
        else if (!_anTabs.length) _anShowEmpty();
      }
      if (name !== "timemap" && typeof stopTmapPlay === "function") stopTmapPlay();  // don't animate a hidden tab
      startLive(name, {loaderJustRan: justLoaded});      // live status for the active tab
      ooNotCountedTabLine(name).catch(() => {});   // R830/R832: what this tab's figures leave out for now, once per tab
      document.body.classList.remove("nav-open");       // close mobile drawer
      closePalette();
      const m = document.querySelector("main"); if (m) m.scrollTop = 0;
      window.scrollTo(0, 0);
      // Each user tab-switch PUSHES a history entry so the browser Back button
      // moves between visited tabs (it used to replaceState, leaving no entries —
      // so Back escaped the app, landing on /unlock). popstate re-renders without
      // re-pushing; the initial load (below) replaces, so /home isn't a dead Back.
      if (location.hash !== "#" + name) {
        if (push) history.pushState(null, "", "#" + name);
        else history.replaceState(null, "", "#" + name);
      }
    }
    document.querySelectorAll(".nav-item[data-tab]").forEach(b =>
      b.addEventListener("click", () => showTab(b.dataset.tab)));
    // Back/Forward navigates the tab history (render only — the URL already moved).
    //
    // hash-anchor-ejects-to-home (P1, 2026-09-08 visual audit): an in-page anchor --
    // Help's table of contents (measured: 50 visible links against 103 headings, ZERO
    // of which carry an `id`), an article body, a law document, any future rendered
    // markdown -- changes location.hash without the hash ever being a tab name. A
    // same-document fragment navigation (clicking such a link, not only a real
    // Back/Forward) fires `popstate` too, so this handler used to run on every such
    // click: showTab found no element "tab-<anchor>", fell back to home, and REWROTE
    // the URL out from under the browser's own native in-page scroll -- ejecting the
    // reader from whatever they were reading (measured: #help -> #home). Route through
    // showTab ONLY when the hash plausibly names a real tab (a rendered `.tab-page`, or
    // one of the legacy redirect targets showTab handles up top); otherwise no-op and
    // let the browser perform its native anchor scroll/restore. Named (not an inline
    // arrow) so tests/test_shell_routing_and_palette.py's node harness can drive the
    // exact function `addEventListener` holds, not a re-implementation of it.
    const _LEGACY_TAB_HASHES = new Set(["database", "ingest", "sources", "wiki"]);
    function _hashIsTab(name) {
      return _LEGACY_TAB_HASHES.has(name) || !!document.getElementById("tab-" + name);
    }
    function _onPopStateRoute() {
      // The guarded call below is recomputed rather than hoisted into a local so this
      // exact call SITE stays byte-identical to the one
      // tests/test_back_button_nav.py already pins ("Back re-renders the tab from the
      // URL") -- only the `_hashIsTab` GUARD around it is new.
      if (_hashIsTab((location.hash || "#home").slice(1)))
        showTab((location.hash || "#home").slice(1), false);
    }
    window.addEventListener("popstate", _onPopStateRoute);
    // imp-ghost-modal-after-back (P1): no popstate listener anywhere closed an open
    // <dialog> -- browser Back while e.g. #ux-export was open left the tab underneath
    // repainted while the dialog's native modal top-layer backdrop stayed active,
    // blocking every click with no visual cue (only Escape recovered). Close EVERY
    // open dialog on Back/Forward via the one shared native mechanism -- this covers
    // all of them (#ux-import/#ux-export/#chart-enlarge/#synth-window/#link-preview/
    // #wiki-tc/#folder-picker/#net-consent/#guide-wizard), not just one.
    //
    // A BARE .close() is not enough: per the <dialog> spec it fires only "close",
    // never "cancel" -- and #net-consent's ensureOnline() Promise only ever resolves
    // via its ok/cancel click handlers OR dlg.oncancel (the same for #guide-wizard's
    // closeGuide bookkeeping, wired to "cancel"). A bare .close() would silently
    // ORPHAN that Promise forever (every ensureOnline() caller hangs with no error),
    // and leave the guide marked not-done. Dispatch a synthetic "cancel" first (the
    // same signal Escape sends) so each dialog's own resolve/cleanup path runs --
    // resolving #net-consent as `false` ("stay offline"), the same safe default as
    // Esc -- THEN force-close (a no-op if the cancel handler already closed it).
    window.addEventListener("popstate", () =>
      document.querySelectorAll("dialog[open]").forEach((d) => {
        d.dispatchEvent(new Event("cancel", {cancelable: true}));
        d.close();
      }));

    // -- Appearance / customization (local-only, never transmitted) --------- //
    const UI_KEY = "oo.ui";
    const UI_DEFAULTS = {theme:"ink", accent:"", density:"comfortable", face:"", sidebar:"expanded"};
    const THEMES = [
      {id:"ink",name:"Ink",c:"#5b9dd9"}, {id:"midnight",name:"Midnight",c:"#8b7dff"},
      {id:"cyber",name:"Cyber",c:"#22d3ee"}, {id:"forest",name:"Forest",c:"#6fbf73"},
      {id:"aubergine",name:"Aubergine",c:"#c084fc"}, {id:"garnet",name:"Garnet",c:"#d96c7f"},
      {id:"solar",name:"Solar",c:"#b58900"}, {id:"sepia",name:"Sepia",c:"#d8a657"},
      {id:"terminal",name:"Terminal",c:"#36d97a"}, {id:"contrast",name:"Contrast",c:"#ffd400"},
      {id:"light",name:"Light",c:"#2f6fb3"},
      {id:"dawn",name:"Dawn",c:"#b4637a"}, {id:"mint",name:"Mint",c:"#2e7d5b"},
      {id:"paper",name:"Paper",c:"#9a6a2f"}, {id:"system",name:"System",c:"#8c95a6"},
    ];
    const ACCENTS = ["", "#5b9dd9", "#7aa2f7", "#8b7dff", "#36d97a", "#e0698f", "#d9a441", "#e8743b", "#2bb3a3"];
    // Bundled OFL typefaces (/static/fonts). "" = the theme's own font; a pick
    // overrides every theme. Variable fonts carry the full weight range
    // (Inter/Outfit go down to Thin 100 — the maintainer's modern-thin ask).
    const FACES = [
      {id:"", name:"Theme default", ff:""},
      {id:"cantarell", name:"Cantarell", ff:'"Cantarell", system-ui, sans-serif'},
      {id:"inter", name:"Inter", ff:'"Inter", system-ui, sans-serif'},
      {id:"outfit", name:"Outfit", ff:'"Outfit", system-ui, sans-serif'},
      {id:"manrope", name:"Manrope", ff:'"Manrope", system-ui, sans-serif'},
      {id:"serif", name:"Source Serif", ff:'"Source Serif 4", Georgia, serif'},
      {id:"mono", name:"JetBrains Mono", ff:'"JetBrains Mono", ui-monospace, monospace'},
    ];

    // THE THEME CULL (Q1123 = b, 0.5 row I, invariant #12 amended 2026-09-15). Three themes
    // measured as near-duplicates of a survivor -- a mean surface ΔE76 under 2 over bg, bg2,
    // panel, panel2, panel3 and border, where the next closest pair is 3.9 -- were retired.
    // A stored pick of one is mapped to its survivor, never silently to the default, and
    // carries the retired theme's own accent (and Arctic's Inter face) so the look barely
    // moves; an accent or face the operator chose themselves is never overwritten. The
    // same map lives in taskmanager.js, pinned equal by tests/test_theme_cull.py.
    const RETIRED_THEMES = {
      slate:  {theme:"ink",   accent:"#7aa2f7"},
      arctic: {theme:"ink",   accent:"#88c0d0", face:"inter"},
      mist:   {theme:"light"},
    };
    let _retiredThemeNote = null;   // {from, to} once per load, announced by app-boot.js
    function getUi() {
      let ui;
      try { ui = {...UI_DEFAULTS, ...JSON.parse(localStorage.getItem(UI_KEY) || "{}")}; }
      catch { return {...UI_DEFAULTS}; }
      const r = RETIRED_THEMES[ui.theme];
      if (r) {
        _retiredThemeNote = {from: ui.theme, to: r.theme};
        ui.theme = r.theme;
        if (!ui.accent && r.accent) ui.accent = r.accent;
        if (!ui.face && r.face) ui.face = r.face;
        try { saveUi(ui); } catch { /* storage refused: mapped again next load */ }
      }
      return ui;
    }
    function announceRetiredTheme() {
      const n = _retiredThemeNote;
      if (!n) return;
      _retiredThemeNote = null;
      const name = (id) => (THEMES.find(x => x.id === id) || {name: id[0].toUpperCase() + id.slice(1)}).name;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] != null ? v[k] : m)));
      toast(tf("The {old} theme was retired as a near-duplicate of {new}, so you are now on {new} with its accent kept.",
        {old: name(n.from), new: name(n.to)}), "warn");
    }
    function saveUi(ui) { localStorage.setItem(UI_KEY, JSON.stringify(ui)); }

    function applyThemeAttr(theme) {
      const eff = theme === "system" ? (_media && _media.matches ? "light" : "")
                : theme === "ink" ? "" : theme;
      const r = document.documentElement;
      if (eff) r.setAttribute("data-theme", eff); else r.removeAttribute("data-theme");
    }
    function applyUi(ui) {
      const r = document.documentElement;
      applyThemeAttr(ui.theme);
      if (ui.accent) r.style.setProperty("--accent", ui.accent); else r.style.removeProperty("--accent");
      const face = FACES.find(f => f.id === (ui.face || ""));
      if (face && face.ff) r.style.setProperty("--ff", face.ff); else r.style.removeProperty("--ff");
      if (ui.density === "compact") r.setAttribute("data-density", "compact"); else r.removeAttribute("data-density");
      if (ui.sidebar === "collapsed") r.setAttribute("data-sidebar", "collapsed"); else r.removeAttribute("data-sidebar");
      r.setAttribute("data-depth", uiDepth(ui));
      paintNavMore();
      // The sidebar-visibility feature was removed (#17, 2026-06-22): the flat nav is
      // always complete (every tab also reachable via the palette), so no nav-item is
      // ever hidden here. A legacy ui.hidden in stored prefs is simply ignored.
    }
    // THE RING DIAL (S05-09 S4; Q1120 = a, Q1121 = a). Three depths, one rule: a depth
    // changes what is PINNED, never what is REACHABLE.
    //   Essentials -- Ring 0 (Home, Feed) pinned; Ring 1 behind the #nav-more row.
    //   Standard   -- Rings 0 and 1 pinned; Ring 2 (each Lead's fine-tuning in
    //                 Settings -> Leads) folded until opened.
    //   Full       -- everything pinned and open. The depth of an install that never
    //                 chose, so an upgrade un-pins nothing; the first-run guide asks, and
    //                 a skipped question gives Standard (Q1121). Essentials only by choice.
    // The top bar (airplane mode, language, task manager, health) and the Settings
    // button are the same at every depth.
    const DEPTHS = ["essentials", "standard", "full"];
    function uiDepth(ui) {
      const d = (ui || getUi()).depth;
      return DEPTHS.includes(d) ? d : "full";
    }
    function setDepth(d) {
      if (!DEPTHS.includes(d)) return;
      const u = getUi(); u.depth = d; saveUi(u); applyUi(u); syncDepthControl();
      if (typeof renderCardCatalog === "function") { try { renderCardCatalog(); } catch { /* not loaded yet */ } }
    }
    function syncDepthControl() {
      const d = uiDepth();
      document.querySelectorAll('input[name="set-depth"]').forEach((i) => { i.checked = i.value === d; });
    }
    // Ring 0: pinned at every depth. Every other sidebar tab is Ring 1, so a tab added
    // later is pinned at Standard and Full without anyone remembering to list it.
    const RING0_TABS = ["home", "feed"];
    let _navMoreOpen = false;
    function paintNavMore() {
      const b = $("nav-more"), nav = $("navGroups");
      if (!b || !nav) return;
      nav.querySelectorAll(".nav-item[data-tab]").forEach((it) => {
        it.setAttribute("data-ring", RING0_TABS.includes(it.getAttribute("data-tab")) ? "0" : "1");
      });
      const n = nav.querySelectorAll('.nav-item[data-ring="1"]').length;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] != null ? v[k] : m)));
      const count = (typeof fmtNum === "function") ? fmtNum(n, 0) : String(n);
      nav.classList.toggle("more-open", _navMoreOpen);
      b.setAttribute("aria-expanded", _navMoreOpen ? "true" : "false");
      const long = b.querySelector(".nav-more-long"), short = b.querySelector(".nav-more-short");
      if (long) long.textContent = _navMoreOpen ? tf("Show fewer", {}) : tf("Show more ({n})", {n: count});
      if (short) short.textContent = _navMoreOpen ? tf("Fewer", {}) : tf("More ({n})", {n: count});
      b.title = _navMoreOpen ? tf("Hide the tabs this depth does not pin", {})
        : tf("Show the {n} tabs this depth does not pin", {n: count});
    }
    (function _wireDepth() {
      const b = $("nav-more");
      if (b) b.addEventListener("click", () => { _navMoreOpen = !_navMoreOpen; paintNavMore(); });
      document.querySelectorAll('input[name="set-depth"]').forEach((i) =>
        i.addEventListener("change", () => { if (i.checked) setDepth(i.value); }));
      syncDepthControl();
      document.addEventListener("oo:langchange", paintNavMore);
    })();
    function setTheme(t)   { const u = getUi(); u.theme = t;   saveUi(u); applyUi(u); buildDrawer(); syncThemeSelect(); }
    function setAccent(a)  { const u = getUi(); u.accent = a;  saveUi(u); applyUi(u); buildDrawer(); }
    function setDensity(d) { const u = getUi(); u.density = d; saveUi(u); applyUi(u); buildDrawer(); }
    function setFace(f)    { const u = getUi(); u.face = f;    saveUi(u); applyUi(u); buildDrawer(); }
    function setSidebar(s) { const u = getUi(); u.sidebar = s; saveUi(u); applyUi(u); buildDrawer(); }
    function toggleSidebar(){ setSidebar(getUi().sidebar === "collapsed" ? "expanded" : "collapsed"); }
    function resetUi() { localStorage.removeItem(UI_KEY); applyUi(getUi()); buildDrawer(); syncThemeSelect();
      toast("Appearance reset to defaults."); }
    // theme-select-lossy-overwrite (P1): the Settings -> General panel's #set-theme
    // select is a lossy 3-way dark/light/system BUCKET of the full 17/18-theme value
    // (Settings -> Graphics is the authoritative picker). _lastSyncedThemeBucket
    // remembers which bucket syncThemeSelect() just assigned, so saveSettings() can
    // tell "the user left this alone" (skip re-applying the bucket default) apart
    // from "the user actually picked a different bucket here" (honor it).
    let _lastSyncedThemeBucket = null;
    function syncThemeSelect() { const t = getUi().theme; const sel = $("set-theme");
      const lightish = ["light", "paper", "dawn", "mint"];
      const bucket = (t === "system" ? "system" : lightish.includes(t) ? "light" : "dark");
      if (sel) sel.value = bucket;
      _lastSyncedThemeBucket = bucket; }
    // The General Theme select applies AT ONCE, like the Graphics swatches beside it: it
    // used to change nothing until "Save preferences", so it looked broken (the journalist
    // walk, 2026-09-30). The local theme is the authoritative one (the server's value is
    // only the first-run seed), so applying here loses nothing; setTheme() re-syncs the
    // bucket, which is why the later Save sees "not changed here" and does not apply twice.
    (function _wireThemeSelect() {
      const sel = $("set-theme");
      if (!sel) return;
      sel.addEventListener("change", () => {
        if (sel.value === _lastSyncedThemeBucket) return;
        setTheme({dark: "ink", light: "light", system: "system"}[sel.value] || "ink");
      });
    })();

    // Appearance now lives in Settings → Appearance (the old drawer is gone).
    // openDrawer() is kept as the single "take me to appearance" entry point so the
    // command palette and any deep link still work; closeDrawer() is a safe no-op.
    // Deep links used by data-on-click bindings (they were inline handler statements).
    function openInsightsTrends() { showTab("insights"); if (_insSubtabs) _insSubtabs.select("trends"); }
    function openSettingsAgenda() { showTab("settings"); (_setSubtabs || {select: showSetCat}).select("agenda"); }
    function openDrawer()  { showTab("settings"); (_setSubtabs || {select: showSetCat}).select("graphics"); }
    function closeDrawer() { /* drawer removed — appearance is a Settings section */ }

    // -- Keyboard shortcuts (local-only, rebindable; UI-shell §4) ----------- //
    // The global shortcuts are stored on THIS DEVICE (localStorage), never transmitted.
    // The command palette (Ctrl/⌘-K) is bound by default; the rest are opt-in (default
    // unset) so a fresh install never hijacks a keystroke. One dispatcher reads the
    // bindings, so a rebind takes effect immediately without reloading.
    const KEYS_KEY = "oo.keys";
    const KB_DEFAULTS = { palette: "Mod+K", home: "", settings: "", airplane: "", help: "" };
    function getKeys() { try { return {...KB_DEFAULTS, ...JSON.parse(localStorage.getItem(KEYS_KEY) || "{}")}; }
      catch { return {...KB_DEFAULTS}; } }
    function saveKeys(k) { localStorage.setItem(KEYS_KEY, JSON.stringify(k)); }
    // Normalize a keydown into a canonical combo string ("Mod+K", "Alt+Shift+H"). Ctrl and
    // Cmd both fold to "Mod" (cross-platform). Returns "" while only a modifier is held.
    function _kbCombo(e) {
      const k = e.key;
      if (!k || ["Control", "Shift", "Alt", "Meta", "OS", "Dead"].includes(k)) return "";
      const parts = [];
      if (e.ctrlKey || e.metaKey) parts.push("Mod");
      if (e.altKey) parts.push("Alt");
      if (e.shiftKey) parts.push("Shift");
      parts.push(k.length === 1 ? k.toUpperCase() : k);
      return parts.join("+");
    }
    function _kbShow(c) { return c ? c.replace("Mod", "Ctrl/⌘") : ""; }
    function _kbInField(el) {
      const tag = el && el.tagName;
      return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (el && el.isContentEditable);
    }
    function _kbActions() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return [
        { id: "palette",  label: t("Open the command palette"), always: true, run: () => openPalette() },
        { id: "home",     label: t("Go to Home"),               run: () => showTab("home") },
        { id: "settings", label: t("Open Settings"),            run: () => showTab("settings") },
        { id: "airplane", label: t("Toggle airplane mode"),     run: () => { if (typeof toggleNetwork === "function") toggleNetwork(); } },
        { id: "help",     label: t("Open Help"),                run: () => showTab("help") },
      ];
    }
    // The single global keydown dispatcher: Escape closes overlays; a bound combo runs its
    // action. A plain-key binding never fires while typing in a field; the palette (Mod-combo)
    // always may. Ctrl/⌘-K keeps its default behaviour unless the user rebinds it.
    function _kbDispatch(e) {
      if (e.key === "Escape") { closePalette(); closeDrawer(); document.body.classList.remove("nav-open"); return; }
      if (_kbRecording) return;   // a rebind capture is in progress
      const combo = _kbCombo(e); if (!combo) return;
      const binds = getKeys(), field = _kbInField(e.target);
      for (const a of _kbActions()) {
        if (binds[a.id] !== combo) continue;
        if (field && !a.always) continue;
        e.preventDefault(); a.run(); return;
      }
    }
    // Settings → Shortcuts: list the shortcuts + rebind the global ones (the recorder
    // captures the next keystroke). Reference rows document the fixed contextual keys.
    let _kbRecording = null;
    function loadShortcuts() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("kb-panel"); if (!host) return;
      const binds = getKeys();
      const rows = _kbActions().map(a => {
        const cur = binds[a.id];
        const chip = cur
          ? `<span class="kb-chip">${esc(_kbShow(cur))}</span>`
          : `<span class="muted">${esc(t("Not set"))}</span>`;
        return `<tr><td>${esc(a.label)}</td><td>${chip}</td>
          <td style="white-space:nowrap">
            <button class="secondary tiny" data-kb-change="${esc(a.id)}">${esc(t("Change"))}</button>
            <button class="secondary tiny" data-kb-clear="${esc(a.id)}"${cur ? "" : " disabled"}>${esc(t("Clear"))}</button>
          </td></tr>`;
      }).join("");
      const ref = [
        [t("Close overlays and dialogs"), "Esc"],
        [t("Move within lists and subtabs"), "← → ↑ ↓"],
        [t("Submit search / run the selection"), "Enter"],
      ].map(([lbl, k]) => `<tr><td>${esc(lbl)}</td><td><span class="kb-chip">${esc(k)}</span></td><td class="muted">${esc(t("Fixed"))}</td></tr>`).join("");
      host.innerHTML =
        `<table><thead><tr><th>${esc(t("Action"))}</th><th>${esc(t("Shortcut"))}</th><th><span class="sr-only">${esc(t("Actions"))}</span></th></tr></thead><tbody>${rows}</tbody></table>
         <div style="margin:8px 0"><button class="secondary tiny" data-on-click="kbReset()">${esc(t("Reset to defaults"))}</button></div>
         <h3 style="margin-top:14px;font-size:14px">${esc(t("Fixed shortcuts"))}</h3>
         <p class="hint muted">${esc(t("These contextual keys are always available and are not rebindable."))}</p>
         <table><tbody>${ref}</tbody></table>`;
      host.querySelectorAll("[data-kb-change]").forEach(b =>
        b.addEventListener("click", () => kbRecord(b.getAttribute("data-kb-change"), b)));
      host.querySelectorAll("[data-kb-clear]").forEach(b =>
        b.addEventListener("click", () => kbClear(b.getAttribute("data-kb-clear"))));
    }
    function kbRecord(id, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_kbRecording) return;
      _kbRecording = id; btn.textContent = t("Press a key…"); btn.classList.add("kb-rec");
      function done() { document.removeEventListener("keydown", onKey, true); _kbRecording = null; }
      function onKey(e) {
        e.preventDefault(); e.stopPropagation();
        if (e.key === "Escape") { done(); loadShortcuts(); return; }   // cancel the capture
        const combo = _kbCombo(e); if (!combo) return;                 // wait for a real key
        const binds = getKeys();
        Object.keys(binds).forEach(k => { if (k !== id && binds[k] === combo) binds[k] = ""; });  // no dup
        binds[id] = combo; saveKeys(binds); done(); loadShortcuts();
      }
      document.addEventListener("keydown", onKey, true);   // capture: beats the global dispatcher
    }
    function kbClear(id) { const b = getKeys(); b[id] = ""; saveKeys(b); loadShortcuts(); }
    function kbReset() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      saveKeys({...KB_DEFAULTS}); loadShortcuts(); toast(t("Shortcuts reset to defaults."));
    }

    // Settings sections (Appearance · General · Wikipedia · Data · Safety).
    function showSetCat(cat) {
      // Button/ARIA state is owned by the ooSubtabs component; this callback
      // switches the panel + does the section's one-time setup.
      document.querySelectorAll("#tab-settings .set-view").forEach(v =>
        v.style.display = (v.id === "set-" + cat) ? "" : "none");
      if (cat !== "advanced") stopSchedRatePoll();  // the scheduler panel moved into Advanced
      // Graphics = Appearance + the alternative-interfaces gallery, fused (remark 11).
      if (cat === "graphics") {
        buildDrawer();                                                    // (re)paint theme/accent state
        if (window.OOGUIs && OOGUIs.renderGallery) OOGUIs.renderGallery();  // the GUIs gallery
      }

      if (cat === "agenda" && !AG.cals.length) loadAgenda();  // calendars/directory live here now
      // loadLlmPrompts/loadCustomPrompts are NOT here any more: their panels moved to
      // Advanced → AI and load when that section is expanded (2026-08-09).
      if (cat === "models") { loadOllamaInstall(); loadLlmModels(); loadLlmHealth(); _llmPullStartPoll(); loadLangDetectCount(); loadAiBackendPanel(); loadVllmStatusPanel(); loadAiSetup(); loadAiHero(); loadAiStore(); loadModelCatalog(); syncKeywordTriageToggle(); syncSourceTagsToggle(); syncPerceptionExtractToggle(); loadPerceptionGate(); syncAiCoordinator(); }  // LLM-management subtab (Q6) — also offer the binary installer + re-check the pill + show any in-progress pull + the dual-backend panel (B1/B2/B4) + the B5 progressive-sweep toggles + the B6 perception-extract toggle/gate
      if (cat === "advanced") _advWire();             // Collection / Sources / Keywords, lazily per section
      if (cat === "general") loadShortcuts();         // the shortcuts panel moved into General (2026-07-31)
      if (cat === "cards") loadCardCatalog();     // the Leads catalogue (PR-7): lazy, one loopback read
      if (cat === "wikipedia") loadWiki();            // moved Wikipedia tracking onShow (dumps load via loadSettings)
      // S04-09: the lane's own summary loads on the same show. Lazily, like the rest
      // of this panel: a status read on every boot for a panel nobody opened is a
      // poll nobody asked for.
      if (cat === "wikipedia" && typeof loadWikiLaneSummary === "function") loadWikiLaneSummary();
      if (cat === "offlinemap") loadOsmMap();         // OSM offline-map region downloads (Group M)
      if (cat === "offlinemap" && typeof loadOsmPicker === "function") loadOsmPicker();   // S05-04 S3
      // The newsletter/PDF import panels moved into Data & backup (2026-07-31). Both
      // calls are cheap and loopback-only -- a count query and a job-status poll -- so
      // they load with the subtab rather than needing the Advanced lazy treatment.
      // Q1151: the undo must be findable a week after the import that created it, not
      // only on the screen that announced it -- so the Data panel reads the attach
      // summary on open, exactly like the remove count beside it.
      // Q222 = b: import HISTORY lives in Settings -> Data & backup, not in a task
      // manager History subtab. A moved panel takes its loader with it (the recorded
      // 2026-08-13 "can't find your keyword triage button" lesson), so it is wired
      // HERE, on the subtab that contains the markup.
      // S04-08 S4: the Storage panel (Q1006/Q1010/Q1011) opens the subtab, so it loads
      // with it -- one loopback read, no network.
      if (cat === "data" && typeof loadLaneStorage === "function") loadLaneStorage();
      if (cat === "data") { loadNewsletterRemoveCount(); loadNewsletterAttach(); _folderImportStartPoll(); loadImportHistory(); loadAlternates(); }
    }

    // ADVANCED subtab (2026-07-31 Settings review): Collection, Sources and Keywords moved
    // into folded <details> sections. Their loaders run when a SECTION IS EXPANDED, never
    // when the subtab is selected -- folded must not mean fetched. That distinction is not
    // cosmetic here: the source catalog can hold ~46k rows, and loading all three eagerly
    // would make opening Advanced the most expensive click in Settings.
    const _ADV_LOADERS = {
      // loadSources() fills #ing-source, which lives in THIS section -- it used to
      // run in the boot essentials and pull the whole catalogue for a <select>
      // nobody had opened yet (2026-09-09).
      collect:  () => { loadScheduler(); loadSources(); },
      // The dry run + two reports. Loopback reads only; the status poll stops with the fold.
      maintenance: () => { loadMaintenance(); },
      // The system prompts and the operator's own extractors (maintainer 2026-08-09:
      // "move the entire Behaviour & prompts section to an AI section in the advanced
      // subtab"). They are a developer surface -- four full prompt textareas and a CRUD
      // form -- and having them under the AI tab made the page a console for a reader
      // who only wanted to switch AI on. Nothing is lost: both panels moved WHOLE, and
      // they load on expand rather than with the subtab.
      // The three progressive-sweep panels live in THIS section too, and their syncs were
      // left behind on the AI subtab when the markup moved -- so opening the section that
      // contains them never asked whether a run existed, and the download links (rendered
      // by the sync) could not appear where the panels actually are. Field report
      // 2026-08-13: "can't find your keyword triage button". A moved panel takes its
      // loader with it.
      ai:       () => {
        loadLlmPrompts(); loadCustomPrompts();
        syncKeywordTriageToggle(); syncSourceTagsToggle(); syncPerceptionExtractToggle();
      },
      // loadUnmanagedLanguages() is listed EXPLICITLY even though loadSources() also
      // calls it: its panel (#unmanaged-lang-panel) lives in THIS section, and once
      // loadSources moved off the boot path the only thing that ever asked for that
      // panel was a section the reader may never expand. A panel that used to appear
      // must not stop appearing because its data now rides on a different fold.
      sources:  () => { loadSrcFacets(); loadManagedSources(); loadCandidates(); loadFeedProposals(); loadUnmanagedLanguages(); },
      // SAFETY, folded in from its retired subtab (rulings 26/42). Its loaders came WITH
      // it: on the subtab they ran on select, and here they run on EXPAND -- folded must
      // not mean fetched. loadAtRestState is a loopback read of the store's encryption
      // state; it is cheap, but running it because someone opened Advanced to change a
      // scheduler knob is still work nobody asked for.
      safety:   () => { loadAtRestState(); loadRebuild(); },  // R702: the rebuild sits beside Compact
      // UNINSTALL & WIPE, its own section (ruling 26). onUninstallMode paints the preview
      // of what the CURRENT mode would delete -- it must run before the panel is read, or
      // the reader sees an empty preview beside an irreversible button.
      uninstall: () => { onUninstallMode(); },
      // Both quality gates + the scope toggles + the bulk catch-up (absorbed from the
      // Sources section, which now points here — never two homes for one control).
      qualification: () => { loadQualificationGates(); loadQualifyBulk(); loadQualQueue(); },
      // The official-statistics producer DIRECTORY is source management, so it lives here;
      // the FIGURES surface moved to Governments → Statistics (2026-07-31).
      stats:    () => { loadStatAgencies(); },
      // The IPCC reports click surface: a local list read only; the fetch is a button.
      ipcc:     () => { if (typeof loadIpccSpm === "function") loadIpccSpm(); },
      medical:  () => { if (typeof loadMedical === "function") loadMedical(); },
      // Row 1149: the conflict lane's local status read; its fetch and import are buttons.
      conflict: () => { if (typeof loadConflict === "function") loadConflict(); },
      // loadKeywordFilter moved off loadSettings with its panel, so it loads here too.
      keywords: () => { loadKeywordExplorer(); loadFamilyCuration(); loadSupergroupCuration();
                        loadKeywordFilter(); loadRingGaps();
                        if (typeof loadEntitySpine === "function") loadEntitySpine(); },
      // The ~500-feed calendar catalogue: plumbing, so it moved out of the Agenda
      // subtab (invariant #8). It no longer loads with the agenda — only on expand.
      calendars: () => { loadFeedDir(); },   // loadFeedDir renders the user calendars too
      // DIAGNOSTICS had no on-expand loader at all, so the Patterns-lens gate panel
      // (Q1124) that lives in it had nothing to fill it -- a panel whose loader stayed
      // behind is the recorded "can't find your keyword triage button" shape. One
      // loopback read of a COUNT, on expand only: folded must not mean fetched.
      // The Bulletin (§16): last section, folded, and its availability check +
      // edition list run on EXPAND like the rest. Both are loopback.
      bulletin: () => { loadBulletin(); },
    };
    // Deep-link into one Advanced section. The old showTab("ingest") / showTab("sources")
    // redirects pointed at subtabs that no longer exist, so every palette entry and
    // "Collect now" button that used them would have landed on nothing. They now select
    // Advanced and OPEN the right section -- which also fires its toggle listener, so the
    // section loads exactly as if the user had opened it by hand.
    function _openAdvanced(section) {
      try { _setSubtabs.select("advanced"); } catch (e) { showSetCat("advanced"); }
      _advWire();
      const d = document.querySelector(`#set-advanced details.adv-sec[data-adv="${section}"]`);
      if (d && !d.open) d.open = true;
      if (d) d.scrollIntoView({block: "start"});
    }
    function _advWire() {
      document.querySelectorAll("#set-advanced details.adv-sec").forEach(d => {
        if (d.dataset.advWired === "1") return;
        d.dataset.advWired = "1";
        d.addEventListener("toggle", () => {
          if (!d.open || d.dataset.advLoaded === "1") return;
          d.dataset.advLoaded = "1";                       // load once, keep the data on re-collapse
          const load = _ADV_LOADERS[d.dataset.adv];
          if (!load) return;
          // One section failing must not take the others down with it.
          try { load(); } catch (e) { console.error("advanced section failed to load", d.dataset.adv, e); }
        });
      });
    }

    function buildDrawer() {
      const ui = getUi();
      $("dr-themes").innerHTML = THEMES.map(t =>
        `<button class="theme-card ${t.id === ui.theme ? "sel" : ""}" data-on-click="setTheme('${t.id}')">
           <span class="tdot" style="background:${t.c}"></span>${esc(t.name)}</button>`).join("");
      $("dr-accents").innerHTML = ACCENTS.map(a =>
        `<button class="sw ${a === ui.accent ? "sel" : ""}" title="${a || "Theme default"}"
           data-on-click="setAccent('${a}')" style="background:${a || "linear-gradient(135deg,var(--muted),var(--accent))"}"></button>`).join("");
      $("dr-density").innerHTML = ["comfortable", "compact"].map(d =>
        `<button class="${d === ui.density ? "sel" : ""}" data-on-click="setDensity('${d}')">${d[0].toUpperCase() + d.slice(1)}</button>`).join("");
      $("dr-faces").innerHTML = FACES.map(f =>
        `<button class="${f.id === (ui.face || "") ? "sel" : ""}" data-on-click="setFace('${f.id}')"
           style="${f.ff ? "font-family:" + esc(f.ff) : ""}">${esc(f.name)}</button>`).join("");
      $("dr-sidebar").innerHTML = [["expanded", "Expanded"], ["collapsed", "Collapsed"]].map(([v, l]) =>
        `<button class="${v === ui.sidebar ? "sel" : ""}" data-on-click="setSidebar('${v}')">${l}</button>`).join("");
      // (The "Tools shown in the sidebar" checklist was removed — #17, 2026-06-22.)
    }

    // -- Command palette = the OMNIBAR (Ctrl/⌘-K; T13 slice 1) -------------- //
    // Static commands (pages/actions/docs) match instantly; from 2 typed
    // characters the palette ALSO federates over the indexed data surfaces
    // (articles via FTS5, keywords, sources, wiki pages, law documents) —
    // debounced and sequence-guarded, never scan-on-type: the endpoint is
    // index-backed and discloses the true totals behind the first three.
    let _palItems = [], _palFiltered = [], _palSel = 0;
    let _omniLive = null, _omniTimer = null, _omniSeq = 0;
    // The palette's page list must include every sidebar tab AND every tab that is
    // reachable but deliberately kept off the sidebar (Search, Wikipedia, Collect,
    // Sources, Custody, Source integrity, Help -- moved elsewhere per the comments on
    // NAV above). NAV supplies the curated label/grouping for both; this then scans
    // the LIVE sidebar (#navGroups .nav-item[data-tab]) and appends anything rendered
    // there that NAV does not already name. That scan is the part that matters: Feed
    // and Observatory were both added to the sidebar (rulings 13/40, 2026-07-18)
    // without a matching NAV row and stayed unreachable from the palette for a cycle
    // (both now have proper NAV rows too) -- this is the safety net so the NEXT
    // sidebar tab can't repeat it silently. A future gap still shows up here, just
    // with a DOM-derived label instead of a curated one -- visible, never invisible.
    function _navPages() {
      const seen = new Set(NAV.map(n => n.id));
      const out = NAV.slice();
      document.querySelectorAll("#navGroups .nav-item[data-tab]").forEach((b) => {
        const id = b.dataset.tab;
        if (!id || seen.has(id)) return;
        seen.add(id);
        const span = b.querySelector("span:not(.badge)");
        out.push({id, label: (span && span.textContent) || id, grp: ""});
      });
      return out;
    }
    function palCommands() {
      const pages = _navPages().map(n => ({grp:"Pages", label:n.label, sub:n.grp, run:() => showTab(n.id)}));
      const actions = [
        {grp:"Actions", label:"Run a search", sub:"Search", run:() => { showTab("search"); setTimeout(() => $("q").focus(), 50); }},
        {grp:"Actions", label:"Collect now (one scraper pass)", sub:"Collect", run:() => { showTab("ingest"); schedulerRunNow(); }},
        {grp:"Actions", label:"Track Wikipedia now", sub:"Wikipedia", run:() => { showTab("wiki"); trackWikiNow(); }},
        {grp:"Actions", label:"Export / Back up…", sub:"Data & backup", run:() => { showTab("settings"); openUnifiedExport(); }},
        {grp:"Actions", label:"Open the User Manual", sub:"Help", run:() => { showTab("help"); openDoc("user-manual"); }},
        {grp:"Actions", label:"Take the tour", sub:"Help", run:() => openTour()},
        {grp:"Actions", label:"Open Settings", sub:"System", run:() => showTab("settings")},
        {grp:"Actions", label:"Customize appearance", sub:"Theme", run:() => openDrawer()},
        // §4c: the palette knew nothing of the 5 keyboard shortcuts (only Mod+K is
        // bound by default -- deliberate, unchanged) or where to bind the other 4.
        // This teaches it the cheap way: point at the panel that already lists and
        // rebinds every one of them, rather than re-describing them here.
        {grp:"Actions", label:"Keyboard shortcuts", sub:"System", run:() => { showTab("settings"); (_setSubtabs || {select: showSetCat}).select("general"); }},
      ];
      const docs = (_docList || []).map(d => ({grp:"Documentation", label:d.title, sub:"Doc",
        run:() => { showTab("help"); openDoc(d.slug); }}));
      return [...pages, ...actions, ...docs];
    }
    function openPalette() {
      _palItems = palCommands();
      _omniLive = null;
      _instLive = null; _instSeq++;      // a fresh palette shows no instant rows from the last one, and drops a reply still in flight
      _palLastRaw = null; _palSel = 0;   // a fresh palette starts on row 0 (Q608)
      _palWireList();
      _palPrevFocus = document.activeElement;  // a11y: restore focus on close (OO-D13-001)
      $("palOverlay").classList.add("open"); $("palette").classList.add("open");
      const i = $("pal-input"); i.value = ""; renderPalette(); setTimeout(() => i.focus(), 30);
    }
    function closePalette() {
      $("palOverlay").classList.remove("open"); $("palette").classList.remove("open");
      if (_palPrevFocus && _palPrevFocus.focus) {
        try { _palPrevFocus.focus(); } catch (_) { /* opener gone */ }
        _palPrevFocus = null;
      }
    }
    // The live half of the omnibar: items built from /api/search/omni results.
    // Each carries a run() like any static command, so keyboard navigation and
    // Enter work unchanged. Group headers disclose the TRUE total behind the
    // first three (the display bound never hides the magnitude).
    // How many of a group's rows the reader actually TYPED. The keywords group appends
    // cross-language SIBLING rows matched by concept, and its `total` is deliberately the
    // PREFIX total (two populations; one number would describe neither) -- so comparing the
    // total against the padded row count hides the "N matches in total" note exactly when
    // siblings are present, i.e. exactly when the group is least self-explanatory.
    function _omniTypedRows(g) {
      return Math.max(0, (g.items || []).length - (g.cross_language_items || 0));
    }
    // The R1 disclosure for a group header. Expansion changed WHICH rows are here, so the
    // surface says so; a REFUSAL is disclosed too, or a search that quietly matched less
    // reads as an ordinary one. Composite strings go through `tf` -- the frame is keyed,
    // the term and the concept are DATA -- and without the i18n engine there is no frame
    // to fill, so it discloses nothing rather than emitting a half-built sentence.
    function _omniCrossNote(cross) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : null;
      const terms = (cross && cross.terms) || [];
      // Only the engine guard is load-bearing. `!terms.length` reads like a second one and
      // is not: with no terms the loop adds nothing and the tail already returns "" --
      // measured over 11 payload shapes, the two versions are byte-identical, so it is a
      // cheap early-out rather than a behaviour, and no test can or should distinguish it.
      if (!tf) return "";
      const parts = [];
      terms.forEach((x) => {
        if (x.expanded && x.concept) {
          parts.push(tf("{term} also matched as the concept \u201c{concept}\u201d",
            {term: x.term, concept: x.concept}));
        } else if (x.declined) {
          parts.push(tf("{term} denotes several concepts, so it was not expanded", {term: x.term}));
        }
      });
      return parts.length ? " · " + parts.join(" · ") : "";
    }
    function _omniItems(q) {
      if (!_omniLive || _omniLive.q !== q) return [];
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : null;
      const head = (label, g) => label + (g.total > _omniTypedRows(g) ? ` · ${g.total} ${t("matches in total")}` : "");
      // Only the two groups R1 actually widened carry the note; sources/wiki/law are
      // untouched by expansion, and labelling them would claim a reach it does not have.
      const crossNote = _omniCrossNote(_omniLive.cross_language);
      const out = [];
      (_omniLive.groups || []).forEach(g => {
        const items = g.items || [];
        // The Wikipedia group also carries the lane's held texts (R52), which can match
        // where no watched page's title or local copy does.
        const laneRows = (g.kind === "wiki" && typeof laneOmniRows === "function") ? laneOmniRows(g.lane, t) : [];
        if (!items.length && !laneRows.length) return;
        if (g.kind === "articles") {
          const grp = head(t("Articles"), g) + crossNote;
          items.forEach(it => out.push({grp, label: it.title || ("#" + it.article_id),
            sub: ooIsoDate(it.published_at) || t("article"),
            run: () => window.open(it.url, "_blank")}));
        } else if (g.kind === "keywords") {
          const grp = head(t("Keywords"), g) + crossNote;
          items.forEach(it => {
            // S3: keyword -> super-group navigation. Plural membership renders every
            // group name (never picks one); the palette row's single action still
            // opens the keyword's own corpus window — the group VIEW is one more
            // click away via the Keywords-subtab chip (richer HTML there).
            const sgNote = (it.supergroups && it.supergroups.length)
              ? " · " + t("part of") + " ⊕ " + it.supergroups.map(g2 => g2.name).join(", ")
              : "";
            // A row the reader did NOT type: it is here because the concept ring carries
            // it in another language. Saying so per row is what stops a sibling reading
            // as a prefix hit -- the group total counts only the typed ones.
            const ringNote = (it.via_ring && tf)
              ? " · " + tf("{term} also matched as the concept \u201c{concept}\u201d",
                  {term: it.term, concept: it.via_ring})
              : "";
            out.push({grp,
              label: it.term + (it.frequency ? ` (${it.frequency})` : ""),
              sub: t("opens its corpus window") + sgNote + ringNote,
              run: () => openCorpus(it.normalized_term)});
          });
        } else if (g.kind === "sources") {
          const grp = head(t("Sources"), g);
          items.forEach(it => out.push({grp, label: it.name, sub: it.domain || "",
            run: () => showTab("sources")}));
        } else if (g.kind === "wiki") {
          const grp = head(t("Wikipedia"), g);
          // A content hit carries a reader url (open the LOCAL article); a watched-page
          // title hit (no url) opens that page's tracked changes, which live in Living
          // sources since R32. A page whose text is also in the corpus answers BOTH ways,
          // so each row says what it opens: two rows with one label that did different
          // things (the second landed on Settings) was the 2026-09-27 re-walk's P-6.
          items.forEach(it => out.push({grp, label: it.title,
            sub: [it.wiki || "", it.url ? t("Local copy") : t("Tracked changes")].filter(Boolean).join(" · "),
            run: it.url ? (() => window.open(it.url, "_blank"))
              : (() => (typeof openWikiTC === "function" && it.page_id != null
                ? openWikiTC(it.page_id, it.title || "", it.wiki || "") : showTab("wiki")))}));
          // R52: the texts the Wikipedia lane holds -- a changed page's latest or previous
          // text, or an earlier version of a followed page -- beside the corpus hits and
          // marked as Wikipedia. A row opens THAT version, where «Add to corpus» adds it.
          const laneGrp = head(t("Wikipedia texts held on this machine"), g.lane || {});
          laneRows.forEach(r => out.push({grp: laneGrp, label: r.label, sub: r.sub, run: r.run}));
        } else if (g.kind === "places") {
          // S05-03 (Q818): the Places this machine holds, matched in every language a
          // source names them; a row opens the Place card.
          const grp = head(t("Places"), g);
          items.forEach(it => out.push({grp, label: it.name,
            sub: [ooPlaceKind(it.kind).text, it.country || "", it.qid || ""].filter(Boolean).join(" · "),
            run: () => (typeof openPlaceCard === "function" ? openPlaceCard(it.id) : null)}));
          // S05-04 S5 (Q817): every other named place of the OSM countries read, a row of the
          // lane behind the same facet; a row opens its object card.
          const osmGrp = head(t("Places in the OpenStreetMap countries you read"), g.osm || {});
          ((g.osm || {}).items || []).forEach(it => out.push({grp: osmGrp, label: it.name || it.object,
            sub: [it.tag || "", it.country || ""].filter(Boolean).join(" · "),
            run: () => (typeof openOsmObjectCard === "function" ? openOsmObjectCard(it.object) : null)}));
        } else if (g.kind === "law") {
          const grp = head(t("World law"), g);
          items.forEach(it => out.push({grp, label: it.title,
            sub: (it.jurisdiction || "").toUpperCase(),
            run: () => showTab("law")}));
        } else if (g.kind === "events") {
          // The catalogue's own two classes, carried not flattened: a fixed civic date
          // shows the date it asserts; a movable summit has none and says "date moves"
          // rather than borrowing a neighbour's. Inventing one here would undo the
          // catalogue's refusal to fabricate it.
          const grp = head(t("Agenda"), g);
          items.forEach(it => out.push({grp, label: it.title,
            sub: (it.confirmed && it.next_occurrence)
              ? it.next_occurrence
              : t("date moves each year — see the official source"),
            run: () => showTab("agenda")}));
        } else if (g.kind === "docs") {
          // Opens AT the passage, not at the top of the document: the backend carries the
          // heading the hit sits under and that heading's anchor.
          const grp = head(t("Help"), g);
          items.forEach(it => out.push({grp,
            label: it.snippet,
            sub: it.title + (it.heading ? " · " + it.heading : ""),
            run: () => { showTab("help"); openDoc(it.slug, it.anchor); }}));
        }
      });
      return out;
    }
    // The INSTANT rung (v0.5, perf-5tb): the newest article titles that start with what is typed,
    // from the first character, answered by the titles-only prefix index. No debounce, because the
    // answer costs about a millisecond; the previous request is aborted and a sequence number drops
    // a late reply, so a slow answer can never overwrite a newer one. It is NOT relevance: the group
    // header says so (informed consent, visible by default) and the ranked /omni answer follows.
    let _instLive = null, _instSeq = 0, _instAbort = null;
    async function _instFetch(q) {
      const seq = ++_instSeq;
      if (_instAbort) { try { _instAbort.abort(); } catch (_) { /* already settled */ } }
      _instAbort = (typeof AbortController === "function") ? new AbortController() : null;
      try {
        // A raw fetch, not api(): api() counts a network failure as "server unreachable", and an
        // aborted keystroke is neither a failure nor news. A local read, never the network.
        const res = await fetch("/api/search/instant?limit=8&q=" + encodeURIComponent(q),
          _instAbort ? {signal: _instAbort.signal} : undefined);
        if (!res.ok) return;
        const d = await res.json();
        if (seq !== _instSeq) return;
        _instLive = Object.assign({q}, d);
        if ($("palette").classList.contains("open") && $("pal-input").value.trim() === q) renderPalette();
      } catch (_e) { /* aborted by the next keystroke, or the server is busy: the ranked rows still come */ }
    }
    function _instItems(q) {
      if (!_instLive || _instLive.q !== q) return [];
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const grp = t("Newest added titles — not ranked, text not searched");
      const out = (_instLive.hits || []).map(h => ({grp, label: h.title || ("#" + h.id),
        sub: [h.source || "", ooIsoDate(h.published_at) || ""].filter(Boolean).join(" · "),
        run: () => window.open("/api/articles/" + h.id + "/view", "_blank")}));  // the LOCAL reader first (invariant #6)
      if (out.length && _instLive.more) {
        out.push({grp, label: t("more titles match — type more to narrow"), sub: "", run: () => {}});
      }
      if (_instLive.index_complete === false) {
        out.push({grp, label: t("The title index does not cover older articles yet — build it"), sub: "",
          run: () => { api("/api/search/instant/build", {method: "POST"}).catch(() => {}); }});
      }
      return out;
    }
    function _omniFetch(q) {
      clearTimeout(_omniTimer);
      _omniTimer = setTimeout(async () => {
        const seq = ++_omniSeq;
        try {
          const d = await api("/api/search/omni?q=" + encodeURIComponent(q));
          if (seq !== _omniSeq) return;  // a newer keystroke superseded this reply
          _omniLive = d;
          if ($("palette").classList.contains("open") && $("pal-input").value.trim() === q) renderPalette();
        } catch (_e) { /* static commands still work; the server logs the why */ }
      }, 160);
    }
    function renderPalette() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const raw = $("pal-input").value.trim();
      const q = raw.toLowerCase();
      const statics = _palItems.filter(it => !q ||
        it.label.toLowerCase().includes(q) || (it.sub || "").toLowerCase().includes(q));
      let live = [];
      let inst = [];
      if (raw.length >= 1) {
        inst = _instItems(raw);
        if (!_instLive || _instLive.q !== raw) _instFetch(raw);
      }
      if (raw.length >= 2) {
        live = _omniItems(raw);
        if (!_omniLive || _omniLive.q !== raw) _omniFetch(raw);
        live.unshift({grp: t("Search"), label: `${t("Run the full Boolean search for")} “${raw}”`,
          sub: "", run: () => { showTab("search"); setTimeout(() => { $("q").value = raw; doSearch(); }, 60); }});
      }
      // Q608 = a: ENTER ALWAYS OPENS THE ANALYSIS WINDOW ON THE TYPED QUERY; a static
      // command needs an explicit selection. So the Analysis row is FIRST whenever
      // anything is typed -- "settings" typed and Enter pressed analyses the word, and
      // the Settings page is one arrow key away. That settles the question the
      // conditional badge used to hedge (docs/ledger/OPEN_QUEUE.md): the ↵ now always
      // sits on the row Enter runs. It opens in a new browser tab (field remark 9).
      // The reader's own separator through the ONE keyed label frame (N-5).
      if (raw) {
        live.unshift({grp: t("Search"), label: ooLabelText(t("Analysis"), `“${raw}”`),
          sub: "↵ ↗", run: () => {
            if (typeof _advHistRecord === "function") _advHistRecord(raw, {});
            openAnalysisInNewTab(raw);
          }});
      }
      // The Claim Workspace (S05-11 S1): the SECOND row, directly under Analysis, so it is
      // one arrow key away and never what Enter runs (Q608 = a keeps Enter on Analysis).
      if (raw) {
        live.splice(1, 0, {grp: t("Search"), label: ooLabelText(t("Check as a claim"), `“${raw}”`),
          sub: t("Claim workspace"), run: () => openClaimWorkspace(raw)});
      }
      // An EXPLICIT selection survives the live results arriving: the omnibar redraws
      // when its fetch lands, and resetting to row 0 then would turn "I arrowed to
      // Settings" into an analysis of the word on the next Enter.
      const prev = (_palLastRaw === raw && _palSel > 0) ? _palFiltered[_palSel] : null;
      // The instant rows come after the Search/Analysis/Claim rows (Enter keeps running Analysis, Q608 = a)
      // and ahead of the ranked ones: they are the first answer, and the ranked rows follow below.
      if (inst.length) {
        let at = 0;
        live.forEach((it, i) => { if (it.grp === t("Search")) at = i + 1; });
        live.splice(at, 0, ...inst);
      }
      _palFiltered = _palOrder(statics, live, raw);
      _palSel = 0;
      if (prev) {
        const keep = _palFiltered.findIndex((it) => it.grp === prev.grp && it.label === prev.label);
        if (keep > 0) _palSel = keep;
      }
      _palLastRaw = raw;
      let html = "", lastGrp = null;
      _palFiltered.forEach((it, i) => {
        if (it.grp !== lastGrp) { html += `<div class="pal-group">${esc(it.grp)}</div>`; lastGrp = it.grp; }
        html += `<div class="pal-item ${i === _palSel ? "sel" : ""}" data-i="${i}">
          ${esc(it.label)}<span class="pal-sub">${esc(it.sub || "")}</span></div>`;
      });
      $("pal-list").innerHTML = html || `<div class="pal-group">No matches</div>`;
    }
    // The palette's row order, PURE so the Enter rule is driven in node
    // (tests/palette_enter_node_test.js): typed text puts the search rows -- the
    // Analysis row first -- above every static match, and Enter runs row 0.
    let _palLastRaw = null;
    function _palOrder(statics, live, raw) {
      return raw ? [...live, ...statics] : statics.slice();
    }
    function palMove(d) {
      if (!_palFiltered.length) return;
      _palSel = (_palSel + d + _palFiltered.length) % _palFiltered.length;
      document.querySelectorAll(".pal-item").forEach(el =>
        el.classList.toggle("sel", +el.dataset.i === _palSel));
      const cur = document.querySelector(".pal-item.sel"); if (cur) cur.scrollIntoView({block:"nearest"});
    }
    // One delegated click listener on the list, wired once, instead of an inline
    // onclick per row: the rows are re-rendered on every keystroke, and the CSP no
    // longer allows inline handlers (S05-09).
    let _palListWired = false;
    function _palWireList() {
      const list = $("pal-list");
      if (_palListWired || !list) return;
      _palListWired = true;
      list.addEventListener("click", (e) => {
        const row = e.target.closest ? e.target.closest(".pal-item") : null;
        if (row && list.contains(row)) palRun(+row.dataset.i);
      });
    }
    function palRun(i) { const it = _palFiltered[i]; if (it) { closePalette(); it.run(); } }
    function palKey(e) {
      if (e.key === "ArrowDown") { e.preventDefault(); palMove(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); palMove(-1); }
      else if (e.key === "Enter") { e.preventDefault(); palRun(_palSel); }
      else if (e.key === "Escape") { closePalette(); }
      else if (e.key === "Tab") { _trapTab($("palette"), e); }  // a11y trap (OO-D13-001)
    }

    // -- Home dashboard ----------------------------------------------------- //
    // Row 1070: a time of day in the APP language. toLocaleTimeString with no locale reads the
    // browser's locale, which the language switcher never changes.
    function fmtClock(ts) {
      const d = ts instanceof Date ? ts : new Date(ts);
      if (isNaN(d)) return "";
      const loc = (window.OOI18N && OOI18N.current && OOI18N.current()) || undefined;
      try { return d.toLocaleTimeString(loc); }
      catch (e) {
        // A tag Intl refuses: the local time in digits, never the browser's own words (as fmtDateTime does).
        const p = (x) => String(x).padStart(2, "0");
        return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
      }
    }
    // Locale-aware date/time in the APP language (not the browser locale), full
    // month name. Shared formatter (parallels the smart units formatter); the
    // i18n DOM walker cannot reach JS-built date strings, so format them here.
    function fmtDateTime(ts, asGiven) {
      // Row 496: a server-written zone-less time is UTC (ooServerTime); asGiven keeps a provider's own string as is.
      const d = (!asGiven && typeof ooServerTime === "function") ? ooServerTime(ts) : new Date(ts); if (isNaN(d)) return "";
      try {
        return new Intl.DateTimeFormat(OOI18N.current(),
          { year: "numeric", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(d);
      } catch (e) {
        // An Intl that refuses the language tag: write the LOCAL time in digits, never the
        // browser's locale (which is not the language the reader chose; open-on-main row 16b).
        const p = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
      }
    }
    // Human, translated labels for the at-a-glance stat keys. The server keys are
    // raw snake_case identifiers (the Database tab + cache rely on them), so the
    // Home strip maps them to translated labels in the UI layer; an unknown key
    // falls back to a prettified form so a new server key never shows raw.
