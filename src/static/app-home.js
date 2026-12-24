/* app-home.js — Home, Leads, draft, source integrity

   The Home surface (stats strip, latest, channels, recent, trending, alerts), the
   briefing with its Lead cards and carousel, the link preview, the research draft,
   and the source-integrity / annotation surfaces the cards reach into.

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
    // ONE label map for the /api/database/stats counts, shared by the Home strip and
    // Library -> Database & storage (loadDbStats), so the two surfaces cannot drift apart
    // again. They had: the Library carried its own map for the three source keys only and
    // printed `commodity_prices` raw, while Home had every key but those three and fell
    // back to `k.replace(/_/g, " ")` -- a string no locale file holds. The i18n gates never
    // saw either gap, because a label reached t() through a variable rather than as a
    // literal; tests/test_clickthrough_b8_fixes.py now checks every value here against the
    // twelve locale files (2026-09-26 click-through H8, P7, S4, S6, U5).
    const HOME_STAT_LABELS = {
      articles: "Articles", sources: "Sources",
      keywords: "Keywords", commodity_prices: "Commodity prices",
      article_links: "Article links", mentioned_dates: "Mentioned dates",
      // Q1114 = a: the three-way split of the sources table, each labelled by what it
      // counts. The first is THE headline source figure (enabled AND qualified, what
      // select_sources admits); the three sum to the flat total by construction.
      sources_qualified: "Sources collecting",
      sources_pending: "Enabled, not qualified",
      // Labelled by its PREDICATE (`enabled IS FALSE`), not by the largest population
      // inside it -- the old label, Discovered candidates, also counted a qualified source
      // the operator had switched off and one whose admission was undone (re-walk S-10,
      // Q1114).
      sources_candidates: "Not enabled",
      // R773 (row 1039): the rows still waiting for a first verdict, and the one source figure every surface that
      // says "sources" shares. Without a label here they printed as their raw keys in every language.
      candidates_not_checked: "Candidates not yet checked",
      sources_counted: "Sources counted",
    };
    // The long form of each split figure, for the #oo-tip hover (invariant #17): what it
    // counts, and that it is one part of the total. The visible surface keeps the
    // predicate; the total and the "collection does not reach them" live here.
    const HOME_SOURCE_SPLIT_HOVER = {
      sources_qualified: "{n} of the {rows} sites in your list ({total} of them count as sources): enabled AND qualified — what collection actually reaches.",
      sources_pending: "{n} of the {rows} sites in your list ({total} of them count as sources): enabled but not qualified — awaiting a verdict, or judged and refused. Collection does not reach them.",
      sources_candidates: "{n} of the {rows} sites in your list ({total} of them count as sources): not enabled — discovered candidates awaiting review, and any source switched off or whose admission was undone. Collection does not reach them.",
    };
    const HOME_SOURCE_SPLIT_KEYS = ["sources_qualified", "sources_pending", "sources_candidates"];
    function homeStatLabel(k) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return t(HOME_STAT_LABELS[k] || k.replace(/_/g, " "));
    }
    // The hover for one split figure, or "" for any other key. `rows` is the flat
    // COUNT(*) when the payload has it, else the sum -- the same number, since the three
    // partition the table; `total` is the R773 source count.
    function homeSourceSplitHover(k, counts) {
      const frame = HOME_SOURCE_SPLIT_HOVER[k];
      if (!frame) return "";
      const c = counts || {};
      const rows = (typeof c.sources === "number") ? c.sources
        : HOME_SOURCE_SPLIT_KEYS.reduce((a, sk) => a + (c[sk] || 0), 0);
      // R773: {total} is the SOURCE count (collected from, or enabled and qualified), never the row count, which
      // also holds candidates nobody has checked; {rows} names the list the three parts split.
      const total = (typeof c.sources_counted === "number") ? c.sources_counted : (c.sources_qualified || 0);
      const F = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, x) => (v && v[x] != null ? String(v[x]) : m)));
      // fmtNum, never toLocaleString(): that reads the BROWSER's locale, which the app's
      // language switcher never changes, so a French strip read "6,402" (click-through
      // B14). Guarded, because node suites extract this function without the formatter.
      const N = (x) => (typeof fmtNum === "function") ? fmtNum(x || 0, 0) : String(x || 0);
      return F(frame, {n: N(c[k]), rows: N(rows), total: N(total)});
    }
    // The strip's entries, in the server's order, except that the flat "sources" figure
    // is REPLACED IN PLACE by its three-way split (S4). Q1114 = a: the flat COUNT(*) blends
    // what collection reaches with discovered candidates and enabled-but-unqualified rows,
    // so beside the split it read as a fourth, bare number describing the corpus -- the
    // Library already hid it for exactly that reason. Without the split (a payload that
    // predates it) the flat figure stays, labelled plainly as before.
    function homeStatEntries(counts) {
      const c = counts || {};
      const split = HOME_SOURCE_SPLIT_KEYS.every(k => typeof c[k] === "number");
      if (!split) return Object.entries(c);
      const entries = Object.entries(c).filter(([k]) => !HOME_SOURCE_SPLIT_KEYS.includes(k));
      const parts = HOME_SOURCE_SPLIT_KEYS.map(k => [k, c[k]]);
      const at = entries.findIndex(([k]) => k === "sources");
      if (at >= 0) entries.splice(at, 1, ...parts); else entries.push(...parts);
      return entries;
    }
    // THE LAST READING, so a LANGUAGE SWITCH repaints the strip from it instead of
    // spending a request. The whole strip sits inside [data-i18n-dyn], so the DOM walker
    // never revisits it, and the oo:langchange listener (app-boot.js) used to repaint only
    // its Wikipedia figure and its read-failure line -- every other label stayed in the
    // previous language until the next 15 s poll (click-through U5). Null until the first
    // paint; a failed read never overwrites them.
    let _homeStatsLast = null;     // {counts, payload} of the last stats painted
    let _homeRunningLast = null;   // the last collection state painted (true / false)
    let _homeGlanceAwaitingI18n = false;
    function repaintHomeGlance() {
      if (_homeStatsLast && !_homeStatsFailed) {
        renderHomeStats(_homeStatsLast.counts, _homeStatsLast.payload, true);
      }
      if (_homeRunningLast !== null) renderHomeStatus(_homeRunningLast);
    }
    // THE BOOT RACE, the same one renderHomeStatsFailure() handles below: boot
    // dispatches no oo:langchange, so a strip painted before the locale map loaded stays
    // English (measured: still English 5 s after a reload in fr). Repaint once from the
    // cache when OOI18N.ready resolves -- a promise, so a late asker still gets an answer.
    function _homeGlanceWhenReady() {
      if (_homeGlanceAwaitingI18n) return;
      if (!(window.OOI18N && OOI18N.ready && OOI18N.ready.then)) return;
      _homeGlanceAwaitingI18n = true;
      OOI18N.ready.then(() => repaintHomeGlance()).catch(() => {});
    }
    // S3.4 (d): a served-stale payload states its REAL age. The counts now come
    // from a background-refreshed cache (S3.2), so on a busy server they can be a
    // minute or two old -- and a number that is quietly old is worse than one that
    // says how old it is. Below the threshold nothing is added: stamping every
    // render with an age would turn a normal reading into a warning.
    //
    // AN OLD VALUE IS NOT A STALE ONE. `cache_age_s` counts from the value's BUILD, and
    // an idle app never rebuilds (nothing was written), so the age grew without bound
    // and every idle install read "(server busy)" beside "Automatic collection: stopped"
    // (2026-09-27 re-walk H-1, P-5, T-4, U-1). The server now says what it knows
    // (served_cache._decorate): a value it VERIFIED unchanged gets no note at all, and
    // "server busy" is said only when a recount has been running for at least the
    // cache's own interval -- measured, never inferred from age. Anything else behind a
    // write says only that a recount is pending.
    const _STALE_NOTE_S = 90;
    function homeStatsAgeNote(payload, t) {
      const age = payload && payload.cache_age_s;
      if (!(typeof age === "number" && age >= _STALE_NOTE_S)) return "";
      if (payload.verified_current === true) return "";
      // The time comes from the payload's own as_of, never from the browser clock
      // minus an age -- two clocks would disagree and the payload's is the one
      // that describes the measurement.
      let stamp = "";
      try {
        const d = new Date(payload.as_of);
        if (!isNaN(d.getTime())) {
          // In the APP language, not the browser's: "as of 08:11 PM" stayed English in fr
          // (click-through U5). The same rule fmtDateTime (app-shell.js) follows.
          const opts = {hour: "2-digit", minute: "2-digit"};
          const loc = (window.OOI18N && OOI18N.current && OOI18N.current()) || undefined;
          try { stamp = d.toLocaleTimeString(loc, opts); }
          catch (_e) { stamp = d.toLocaleTimeString([], opts); }
        }
      } catch (e) { stamp = ""; }
      if (!stamp) return "";
      const run = payload.recount_running_s, ttl = payload.cache_ttl_s;
      const busy = typeof run === "number" && typeof ttl === "number" && run >= ttl;
      const frame = busy ? t("as of {time} (server busy)") : t("as of {time} (recount pending)");
      return frame.replace("{time}", () => stamp);
    }
    function renderHomeStats(counts, payload, fromCache) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("home-stats"); if (!el) return;
      // Real stats are what the strip shows now, whichever path painted them. A poll
      // that succeeds after a failed first read used to leave the failure flag set, so a
      // language switch would have repainted the failure line over real numbers.
      _homeStatsLast = {counts, payload};
      _homeStatsFailed = false;
      const entries = homeStatEntries(counts);
      const allZero = entries.length > 0 && entries.every(([, v]) => !v);
      const note = homeStatsAgeNote(payload, t);
      // A split figure carries its own hover, so it owns that attribute: data-i18n-dyn
      // keeps the walker from caching the already-translated title as "the English".
      const item = ([k, v]) => {
        const hover = homeSourceSplitHover(k, counts);
        const attrs = hover ? ` title="${esc(hover)}" data-i18n-dyn` : "";
        const n = (typeof fmtNum === "function") ? fmtNum(v || 0, 0) : String(v || 0);
        return `<span class="s"${attrs}><b>${n}</b> <span>${esc(homeStatLabel(k))}</span></span>`;
      };
      el.innerHTML = (entries.length && !allZero)
        ? entries.map(item).join("")
          + (note ? `<span class="s muted">${esc(note)}</span>` : "")
        : `<div class="muted">${esc(t("Your library is empty — head to Collect to gather your first material."))}</div>`;
      // Q714 = a: the Wikipedia lane gets "its own figure" on the strip, appended
      // rather than merged. Its own, because a page this lane FOLLOWS is not an
      // article in the press corpus unless its text was stored -- adding it to the
      // articles headline would inflate a number the ruling says "stays press unless
      // a lane filter is chosen".
      // A repaint from the cache re-appends the figure from ITS cache and never asks
      // the lane again; with no cached figure there is nothing to put back (a lane that
      // has not measured renders nothing, and a first read still in flight appends
      // itself when it lands).
      if (!fromCache) renderHomeWikiFigure();
      else if (_homeWikiLane) renderHomeWikiFigure(true);
      renderHomeNotScreened(payload);
      _homeGlanceWhenReady();
    }

    // R830 (row 408 PR 3): imported articles the junk screening has not reached yet. They stay readable and searchable, and
    // every figure on Home leaves them out until they are screened, so the strip says how many, once, and says nothing at 0.
    function renderHomeNotScreened(payload) {
      const el = $("home-stats");
      if (!el) return;
      const old = $("home-not-screened");
      if (old) old.remove();
      // R831(2): the article total is a STATUS total, so it keeps counting every article and says what it holds; each
      // part shows only above 0, and a count the server could not read is absent rather than a 0.
      const nc = (payload && payload.not_counted) || {};
      const i18n = (typeof window !== "undefined" && window.OOI18N) || null;
      const F = (i18n && i18n.tf)
        ? i18n.tf
        : ((s2, v) => s2.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const num = (n) => (typeof fmtNum === "function") ? fmtNum(n, 0) : String(n);
      const parts = [], hovers = [];
      if (typeof nc.quarantined === "number" && nc.quarantined > 0)
        parts.push(F("of which quarantined: {n}", {n: num(nc.quarantined)}));
      if (typeof nc.not_screened === "number" && nc.not_screened > 0) {
        parts.push(F("of which not screened yet: {n}", {n: num(nc.not_screened)}));
        hovers.push(ooNotCountedHover("screened"));
      }
      if (typeof nc.not_analysed === "number" && nc.not_analysed > 0) {
        parts.push(F("of which not analysed yet: {n}", {n: num(nc.not_analysed)}));
        hovers.push(ooNotCountedHover("analysed"));
      }
      if (!parts.length) return;
      const span = document.createElement("span");
      span.className = "s";
      span.id = "home-not-screened";
      span.textContent = parts.join("; ");
      if (hovers.length) span.title = hovers.join(" ");
      span.setAttribute("data-i18n-dyn", "");
      el.appendChild(span);
    }

    // Q714's own figure: "Wikipedia: N pages · M changes today".
    //
    // APPENDED ASYNCHRONOUSLY AND NEVER BLOCKING THE STRIP. The lane read is a second
    // request; making the strip wait for it would delay every figure on it for one that
    // is absent on most installs. A lane that has never run renders NOTHING here rather
    // than a zero -- an operator who has not turned it on is not owed a figure saying
    // their Wikipedia is empty, and a zero beside real counts reads as a measurement.
    //: The last reading, so a LANGUAGE SWITCH repaints from it instead of spending a
    //: request. Null until the first read; `false` is never stored, because a failed
    //: read leaves the previous figure standing rather than blanking it.
    let _homeWikiLane = null;

    async function renderHomeWikiFigure(cached) {
      const el = $("home-stats");
      if (!el) return;
      let lane = cached ? _homeWikiLane : null;
      if (!lane) {
        try { lane = await api("/api/wiki/lane/status"); } catch (_e) { return; }
      }
      if (!lane || lane.measured !== true) return;
      _homeWikiLane = lane;
      const i18n = (typeof window !== "undefined" && window.OOI18N) || null;
      const F = (i18n && i18n.tf)
        ? i18n.tf
        : ((s2, v) => s2.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const span = document.createElement("span");
      span.className = "s";
      span.id = "home-wiki-figure";
      const N = (x) => (typeof fmtNum === "function") ? fmtNum(x || 0, 0) : String(x || 0);
      span.textContent = F("Wikipedia: {pages} pages · {changes} changes today", {
        pages: N(lane.pages),
        changes: N(lane.changes_today),
      });
      // The method and the SEPARATENESS in the hover (invariant #17's layering); the
      // figure itself stays whole on the visible surface.
      span.title = (i18n && i18n.t ? i18n.t : ((x) => x))(
        "Counted by the Wikipedia lane itself, separately from your article count: a page this lane follows is not an article in your corpus unless its text was stored. Today means since local midnight."
      );
      // The strip is inside a [data-i18n-dyn] subtree, so this node owns its own text
      // and the walker must not cache it -- the frozen-locale trap this file already
      // records one function up.
      span.setAttribute("data-i18n-dyn", "");
      const existing = $("home-wiki-figure");
      if (existing) existing.remove();
      el.appendChild(span);
    }
    function renderHomeStatus(running) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("home-status"); if (!el) return;
      _homeRunningLast = !!running;
      _homeGlanceWhenReady();
      const priv = t("Your corpus stays on this machine — no cloud, no telemetry; fetching follows your Network mode.");
      // ONE keyed frame around the state pill, never a label with a colon welded on after
      // t(): the colon is the locale's to write (French puts a space before it, Chinese and
      // Japanese use a full-width one). The frame is translated with a placeholder the
      // pill's markup then replaces, so the pill stays markup and the words stay a key.
      //
      // The state WORD is inside the frame too, one whole sentence per state, with the
      // pill's edges as two markers the translator places: the generic "stopped" key is
      // shared with the scheduler pill, and its French 'arrêté' could not agree with the
      // feminine 'collecte' (re-walk U-10, 'Collecte automatique : arrêté').
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const line = running
        ? tf("Automatic collection: {pill}running{endpill}", {pill: "\u0001", endpill: "\u0002"})
        : tf("Automatic collection: {pill}stopped{endpill}", {pill: "\u0001", endpill: "\u0002"});
      const [pre, rest] = line.split("\u0001");
      const [word, post] = String(rest || "").split("\u0002");
      const pill = `<span class="pill ${running ? "ok" : ""}">${esc(word || "")}</span>`;
      el.innerHTML = esc(pre) + pill + esc(post || "") + " " +
        `· <span class="muted">${esc(priv)}</span>`;
    }
    // ======================= FEED (rulings 8-13, 40-41) =======================
    // The corpus as a reading surface. Everything by default, in an order nothing chose
    // for you, cards carrying their own top keywords and expanding in place.
    //
    // SEEN/UNSEEN IS TWO NUMBERS, NOT A READING LOG. The shuffled order is a permutation,
    // so "everything I have scrolled past" is exactly "every key below where I am" -- the
    // seed plus a watermark. Both live here, in localStorage, and neither the server nor
    // the corpus nor a backup ever holds a record of which articles were read. A reading
    // history is a surveillance artifact for the people this app is for; the cheapest way
    // not to leak one is not to have one.
    const _FEED_SEED_KEY = "oo.feed.seed";
    const _FEED_MARK_KEY = "oo.feed.mark";     // the cursor reached, per order
    const _FEED_ORDER_KEY = "oo.feed.order";
    let _feedBusy = false, _feedDone = false, _feedHeld = null;
    // What the walk has DRAWN, so a language switch repaints the Feed without a request:
    // every row appended so far, the last page (its method + caveat), and the last
    // failure's message (null when the last page landed). The controls, the held-back
    // line, "Load more" and each card's chrome are written with t() in the reader's
    // language, and the DOM walker records a node's FIRST-SEEN text as "the English", so
    // after a switch that started in French they stayed French in ar, zh and en (re-walk
    // T-3, found again on this tab by the batch review). See _repaintFeed.
    let _feedRows = [], _feedLast = null, _feedErr = null;
    // Bumped by every restart (reshuffle, start-from-the-top, order switch). A page
    // that was already in flight when one of those happened belongs to the ORDER the
    // reader just left, so it is discarded on arrival rather than appended.
    let _feedGen = 0;

    function _feedSeed() {
      // Persisted per session (ruling 8): a seed drawn fresh on every load would reshuffle
      // under the reader's feet and show the same articles again. A LARGE random value --
      // the endpoint spreads it anyway, but there is no reason to hand it a small one.
      let s = 0;
      try { s = parseInt(localStorage.getItem(_FEED_SEED_KEY) || "0", 10) || 0; } catch (e) { s = 0; }
      if (!s) {
        s = Math.floor(Math.random() * 2147483646) + 1;
        try { localStorage.setItem(_FEED_SEED_KEY, String(s)); } catch (e) { /* private mode: a fresh order each load */ }
      }
      return s;
    }
    function _feedOrder() {
      try { return localStorage.getItem(_FEED_ORDER_KEY) === "recent" ? "recent" : "shuffled"; }
      catch (e) { return "shuffled"; }
    }
    function _feedMark(order) {
      try { return localStorage.getItem(_FEED_MARK_KEY + "." + order) || ""; } catch (e) { return ""; }
    }
    function _feedSetMark(order, cursor) {
      try {
        if (cursor) localStorage.setItem(_FEED_MARK_KEY + "." + order, cursor);
        else localStorage.removeItem(_FEED_MARK_KEY + "." + order);
      } catch (e) { /* nothing to remember is a worse feed, never a broken one */ }
    }
    // Ruling 41: BOTH resets, because they are different asks. Reshuffle = a new order,
    // from the top. Clear seen = the same order, from the top. Neither touches an article.
    function feedReshuffle() {
      try { localStorage.removeItem(_FEED_SEED_KEY); } catch (e) { /* ignore */ }
      _feedSetMark("shuffled", ""); _feedSetMark("recent", "");
      if ($("feed-list")) { _feedRestart(); }
    }
    function feedClearSeen() {
      _feedSetMark("shuffled", ""); _feedSetMark("recent", "");
      if ($("feed-list")) { _feedRestart(); }
    }
    function _feedSetOrder(order) {
      try { localStorage.setItem(_FEED_ORDER_KEY, order); } catch (e) { /* ignore */ }
      _feedRestart();
    }
    function _feedRestart() {
      // The bump must come FIRST: it is what lets loadFeed run while a page is still in
      // flight without the two of them racing to append.
      _feedGen++; _feedBusy = false;
      _feedDone = false; _feedHeld = null;
      _feedRows = []; _feedLast = null; _feedErr = null;
      const list = $("feed-list"); if (list) list.innerHTML = "";
      loadFeed(true);
    }

    function _feedControls() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("feed-controls"); if (!host) return;
      const order = _feedOrder();
      const btn = (v, label, tip) =>
        `<button class="tiny${order === v ? "" : " ghost"}" aria-pressed="${order === v}" `
        + `data-on-click="_feedSetOrder('${v}')" title="${esc(tip)}">${esc(label)}</button>`;
      host.innerHTML =
        `<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px">`
        + `<span class="muted" style="font-size:.85em">${ooLabelHtml(esc(t("Order")), "").trimEnd()}</span>`
        + btn("shuffled", t("Shuffled"), t("A fixed order chosen by a seed — it uses each article's id and that seed and nothing else."))
        + btn("recent", t("Newest first"), t("By publication date, newest first."))
        + `<button class="tiny ghost" style="margin-inline-start:8px" data-on-click="feedReshuffle()" `
        + `title="${esc(t("Draw a new order and start again from the top."))}">${esc(t("Reshuffle"))}</button>`
        + `<button class="tiny ghost" data-on-click="feedClearSeen()" `
        + `title="${esc(t("Keep this order and start again from the top."))}">${esc(t("Start from the top"))}</button>`
        + `</div>`;
    }

    function _feedCard(a) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const kws = (a.keywords || []).map(k =>
        `<button type="button" class="an-facet" data-on-click="openAnalysisFor(${esc(JSON.stringify(k.term))})" `
        + `title="${esc(t("Mentions in this article — open this keyword's corpus."))}">`
        + `<span translate="no">${esc(k.term)}</span> <span class="muted">${k.count}</span></button>`).join(" ");
      const when = ooArticleDateHtml(a);  // row 457: escaped HTML, the feed's date flagged as such
      const lang = a.language || a.detected_language || "";
      // Ruling 12: expanding is a class toggle over text ALREADY in the payload -- a feed
      // that fetches on every "read more" stutters, and a reader who opened one card has
      // not asked to wait.
      const more = (a.excerpt_full || "").length > (a.excerpt || "").length;
      return `<article class="feed-card" data-aid="${a.id}">`
        + `<h3 class="feed-t"><a href="${esc(a.reader_url)}" target="_blank" rel="noopener">`
        + `${esc(a.title) || `<span class="muted">${esc(t("(untitled)"))}</span>`}</a></h3>`
        + `<div class="feed-meta muted">${esc(a.source || "")}${ooFetchedOffSiteNote(a)}`
        + (when ? ` · ${when}` : "")
        + (lang ? ` · ${ooLangCell(lang)}` : "")
        // The tone this article ALREADY carries (scored at ingest, stored on the row).
        // _toneChip, not _anToneChip: the language segment is right there, so the
        // deduced-language half would repeat it.
        + _toneChip(a)
        + (a.provenance ? ` · ${esc(t(a.provenance))}` : "")
        + `</div>`
        + (kws ? `<div class="feed-kw">${kws}</div>` : "")
        + `<p class="feed-x" data-short="${esc(a.excerpt || "")}" data-full="${esc(a.excerpt_full || "")}">`
        + `${esc(a.excerpt || "")}${more ? "…" : ""}</p>`
        + (more
            ? `<button class="tiny ghost" data-on-click="_feedExpand(this)">${esc(t("Read more"))}</button> `
            : "")
        + (a.truncated
            ? `<span class="muted" style="font-size:.85em">${esc(t("This is the opening of the article — open it to read the rest."))}</span>`
            : "")
        + `</article>`;
    }
    function _feedExpand(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const card = btn.closest(".feed-card"); if (!card) return;
      const p = card.querySelector(".feed-x"); if (!p) return;
      const open = p.dataset.open === "1";
      p.textContent = open ? p.dataset.short + "…" : p.dataset.full;
      p.dataset.open = open ? "" : "1";
      btn.textContent = t(open ? "Read more" : "Show less");
    }

    async function loadFeed(reset) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const list = $("feed-list"); if (!list || _feedBusy || (_feedDone && !reset)) return;
      _feedBusy = true;
      const gen = _feedGen;
      _feedControls();
      const order = _feedOrder();
      const more = $("feed-more");
      // Held (row 367): a switch while the page is in flight redraws this line; the page that lands draws over it.
      if (more) ooLiveHtml(more, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const p = new URLSearchParams({ order, limit: "20" });
        if (order === "shuffled") p.set("seed", String(_feedSeed()));
        const mark = reset ? "" : _feedMark(order);
        if (mark) p.set("after", mark);
        const d = await api("/api/feed?" + p.toString());
        // A RESTART HAPPENED WHILE THIS WAS IN FLIGHT. Appending now would put rows from
        // the order the reader left into the order they chose, and -- worse -- write this
        // page's cursor over the cleared mark, so the next scroll would send the NEW seed
        // with a cursor from the OLD permutation and silently skip everything between
        // them. Skipping is the one thing a keyset walk over a bijection is supposed to
        // make impossible, so this page is dropped instead.
        if (gen !== _feedGen) return;
        if (d.held_back) _feedHeld = d.held_back;
        const rows = d.results || [];
        list.insertAdjacentHTML("beforeend", rows.map(_feedCard).join(""));
        for (const a of rows) _feedRows.push(a);
        _feedLast = d; _feedErr = null;
        _feedSetMark(order, d.next_cursor || "");
        _feedDone = !d.has_more || !d.next_cursor;
        _feedNote(d);
        if (more) more.innerHTML = _feedMoreHtml();
      } catch (e) {
        // Same reason as the discard above: a page the reader has already navigated away
        // from must not report ITS failure over the walk that replaced it.
        if (gen === _feedGen) {
          _feedErr = (e && e.message) || "";
          if (more) more.innerHTML = _feedMoreHtml();
        }
      } finally {
        // Only the CURRENT walk may release the flag: a discarded page returning late
        // would otherwise clear the busy flag of the walk that replaced it.
        if (gen === _feedGen) _feedBusy = false;
      }
    }
    // The line under the list, from what the walk last reached: the end of the pass, more
    // to load, or the last failure (the server's own words, or the keyed fallback).
    function _feedMoreHtml() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_feedErr != null) return `<div class="note err">${esc(_feedErr || t("The feed could not load."))}</div>`;
      return _feedDone
        ? `<div class="muted" style="margin:10px 0">${esc(t("That is the end of this pass."))}</div>`
        : `<button class="tiny" data-on-click="loadFeed(false)">${esc(t("Load more"))}</button>`;
    }
    // THE REPAINT, called from app-boot.js's ONE `oo:langchange` listener. Redraws the
    // controls, the cards, the note and the line under the list from what the walk already
    // holds -- NEVER a fetch, and nothing at all for a Feed that was never opened. A card
    // the reader had expanded stays expanded: it is the same text, in a new frame.
    function _repaintFeed() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const ctl = $("feed-controls"), list = $("feed-list"), more = $("feed-more");
      if (!ctl || !ctl.children.length) return;
      _feedControls();
      if (list && _feedLast) {
        const open = new Set();
        list.querySelectorAll('.feed-x[data-open="1"]').forEach((p) => {
          const c = p.closest(".feed-card"); if (c) open.add(c.getAttribute("data-aid"));
        });
        list.innerHTML = _feedRows.map(_feedCard).join("");
        if (open.size) {
          list.querySelectorAll(".feed-card").forEach((c) => {
            if (!open.has(c.getAttribute("data-aid"))) return;
            const b = c.querySelector('button[data-on-click^="_feedExpand"]');
            if (b) _feedExpand(b);
          });
        }
        _feedNote(_feedLast);
      }
      if (more) {
        // A page in flight writes its own line when it lands, in the new language.
        if (_feedBusy) more.innerHTML = `<div class="muted">${esc(t("Loading…"))}</div>`;
        else if (_feedLast || _feedErr != null) more.innerHTML = _feedMoreHtml();
      }
    }

    // The note above the list. It carries the method + the caveat the endpoint sends (both
    // orders miss articles that arrive mid-scroll, in opposite directions) and, when the
    // feed is shorter than the corpus, WHY -- an empty column with no explanation reads as
    // "you have collected nothing", which on a corpus whose qualification pass has not run
    // is simply false.
    function _feedNote(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("feed-note"); if (!el) return;
      let h = `<span class="muted">${ooSaidHtml(d, "method")}</span>`;
      if (d.caveat) h += `<div class="card-caveat">${ooSaidHtml(d, "caveat")}</div>`;
      const held = _feedHeld;
      if (held && (held.quarantined || held.source_not_qualified)) {
        const bits = [];
        const N = (x) => (typeof fmtNum === "function") ? fmtNum(x, 0) : String(x);
        if (held.source_not_qualified) {
          bits.push(t("{n} held back: their source has not been qualified yet")
            .replace("{n}", () => N(held.source_not_qualified)));
        }
        if (held.quarantined) {
          bits.push(t("{n} held back as quarantined")
            .replace("{n}", () => N(held.quarantined)));
        }
        h += `<div class="card-caveat">${esc(bits.join(" · "))}</div>`;
      }
      el.innerHTML = h;
    }

    // Infinite scroll, ONE observer on the sentinel -- no scroll handler, no polling, and
    // it only ever fires while the Feed tab is the visible one.
    let _feedObs = null;
    function _wireFeed() {
      _feedControls();
      const list = $("feed-list");
      if (list && !list.children.length) loadFeed(true);
      const more = $("feed-more");
      if (more && !_feedObs && window.IntersectionObserver) {
        _feedObs = new IntersectionObserver((entries) => {
          if (entries.some(e => e.isIntersecting)) loadFeed(false);
        }, { rootMargin: "400px" });
        _feedObs.observe(more);
      }
    }

    // The stats strip's honest read-failure line, rendered from ONE place so a
    // language switch can re-derive it -- measured defect, 2026-09-09, fr locale.
    //
    // `#home-stats` lives inside a `[data-i18n-dyn]` subtree, which the i18n DOM
    // walker deliberately never touches (it would cache an already-translated
    // string as "the original English" and freeze the node forever). That opt-out
    // is correct, and it means anything rendered in here must translate ITSELF, at
    // render time, and must re-render when the locale changes. This line did the
    // first and not the second, so it froze in whichever locale was loaded at the
    // moment of failure -- and at boot that is English, because loadHome() races
    // the locale fetch and can win. Verified in Chromium at fr: the briefing's own
    // failure line, which sits OUTSIDE a dyn subtree and so is reachable by the
    // walker, translated correctly while this one stayed English, and a forced
    // `OOI18N.apply()` could not repair it.
    //
    // Registered with the `oo:langchange` handler in app-boot.js, beside the map,
    // the sources table and the briefing -- the same convention, for the same
    // reason. The flag is what keeps the re-render honest: it repaints ONLY a
    // strip that is actually showing the failure, never over real stats.
    let _homeStatsFailed = false;
    let _homeStatsAwaitingI18n = false;
    function renderHomeStatsFailure() {
      const host = $("home-stats");
      if (!host) return;
      const paint = () => {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        host.innerHTML = `<div class="muted" role="alert" style="color:var(--err)">`
          + `<span aria-hidden="true">⚠</span> `
          + esc(t("The corpus stats could not be read just now — that is not the same as an empty corpus."))
          + `</div>`;
      };
      paint();
      // THE BOOT RACE. A language SWITCH is covered by the oo:langchange handler in
      // app-boot.js, but boot itself dispatches no event -- OOI18N.init() loads the
      // locale asynchronously, and if this failure renders first it renders in
      // English with nothing left to repair it. `OOI18N.ready` is the readiness
      // signal for exactly that (a promise, so a late asker still gets an answer).
      // Repaint once when it resolves, and only if this strip is still the thing on
      // screen -- never over real stats that arrived in the meantime.
      if (!_homeStatsAwaitingI18n && window.OOI18N && OOI18N.ready && OOI18N.ready.then) {
        _homeStatsAwaitingI18n = true;
        OOI18N.ready.then(() => { if (_homeStatsFailed) paint(); }).catch(() => {});
      }
    }
    function homeStatsIsShowingFailure() { return _homeStatsFailed; }

    async function loadHome() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // AUDIT §4.2 (P0): a malformed 200 used to slip through api() as a raw,
      // truthy string, so THIS try never threw -- renderHomeStats(undefined, ...)
      // ran instead and printed "your library is empty" over a real 453-article
      // corpus, with zero sign anything had gone wrong. api() now throws on an
      // unreadable answer, so this catch is reachable for real; make it say the
      // true, distinct fact loudly (role="alert" + the caveat colour) rather
      // than fall back to a plain, easy-to-miss "unavailable" that a skimming
      // reader could confuse for "there is nothing here yet".
      try { const s = await api("/api/database/stats"); _homeStatsFailed = false; renderHomeStats(s.counts, s); }
      catch (e) { _homeStatsFailed = true; renderHomeStatsFailure(); }
      try { const sc = await api("/api/scheduler/status"); renderHomeStatus(sc.running); }
      catch (e) { renderHomeStatus(false); }
      loadBriefing();
      // Row 553: the text-analysis libraries changed and the corpus mixes two analyses (once, dismissible).
      if (typeof loadLibraryChangeNotice === "function") loadLibraryChangeNotice("home");
      // Row 1028: a state file of the user's own that could not be read and was kept aside (named until moved or deleted).
      loadSetAsideNotice();
      loadHomeAlerts();
      loadHomeTrends();
      // Each panel decides its OWN visibility (it hides when it has nothing), and the
      // subtab list is built from the panels that actually have something to show. So
      // the sync runs from HERE, once each loader has settled, rather than inside the
      // loaders: their fail-safe hide statements are pinned verbatim by
      // test_ui_channel_facet / test_ui_home_latest / test_ui_home_recent, and those
      // guards protect a real honesty property (a panel with no data must hide) that
      // this change has no business touching.
      const pRecent = loadHomeRecent();
      const pLatest = loadHomeLatest();
      const pChannels = loadHomeChannels();
      Promise.allSettled([pRecent, pLatest, pChannels]).then(_syncHomeSubtabs);
      refreshDraftCount();
    }
    // Home "Latest in your corpus" (wave 4 I / GET /api/insights/latest): a recency LENS
    // with transparent substance FILTERS — newest first by COLLECTION time (un-spoofable,
    // never the publisher's claimed date), gated by the min-words AND min-cited-sources
    // thresholds the user sets AND sees, near-identical wire reprints collapsed. Each row
    // shows its REAL word count + cited-source count + channel — counts, NEVER a score.
    // The facet <select>s (content type + tag) are populated once from the endpoint's
    // window-wide options (independent of the active gates) and preserve the selection.
    // Hidden until the corpus has recent articles so Home is never blank-and-silent (the
    // Briefing still renders); when it HAS articles but none pass the gates it shows the
    // panel with an honest "loosen the gates" message so the controls stay reachable.
    let _homeLatestPayload = null;   // the last payload read; see _renderHomeLatest
    async function loadHomeLatest() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const panel = $("home-latest-panel"), box = $("home-latest");
      if (!panel || !box) return;
      const mw = Math.max(0, parseInt(($("latest-minwords") || {}).value, 10) || 0);
      const ms = Math.max(0, parseInt(($("latest-minsources") || {}).value, 10) || 0);
      const ct = (($("latest-channel") || {}).value || "").trim();
      const tg = (($("latest-tag") || {}).value || "").trim();
      const collapse = ($("latest-collapse") ? $("latest-collapse").checked : true) ? "1" : "0";
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // held until the rows land (row 367)
      // Dropped first, so a failed read leaves nothing a language switch could redraw
      // over the hidden panel.
      _homeLatestPayload = null;
      try {
        const p = new URLSearchParams({
          limit: "12", min_words: String(mw), min_sources: String(ms),
          collapse, facets: "1",
        });
        if (ct) p.set("content_type", ct);
        if (tg) p.set("tag", tg);
        _homeLatestPayload = await api("/api/insights/latest?" + p.toString());
        _renderHomeLatest();
      } catch (e) { panel.hidden = true; box.innerHTML = ""; }
    }
    // THE LAST PAYLOAD and ITS RENDER HALF, split for the same reason as the channel
    // chips below: the rows carry their channel's NAME, "words" and "cited sources"
    // translated at render time, and the facet options likewise, so after a live switch
    // they stayed in the old language (the frozen-locale class, re-walk T-3 / U-8).
    // `oo:langchange` redraws from the payload, never a fetch.
    function _renderHomeLatest() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const panel = $("home-latest-panel"), box = $("home-latest");
      const d = _homeLatestPayload;
      if (!panel || !box || !d) return;
      {
        const arts = d.articles || [];
        const types = d.available_content_types || {};
        const tags = d.available_tags || [];
        // No recent articles in the corpus at all (not just "none pass the gates") ->
        // hide the panel entirely so Home is never blank-and-silent.
        if (!arts.length && !Object.keys(types).length && !tags.length) {
          panel.hidden = true; return;
        }
        panel.hidden = false;
        _fillLatestFacet($("latest-channel"), t("All channels"),
          Object.keys(types).map(k => ({v: k, label: homeChannelLabel(k), n: types[k]})));
        _fillLatestFacet($("latest-tag"), t("All tags"),
          tags.map(x => ({v: x.tag, label: x.tag, n: x.articles})));
        if (!arts.length) {
          box.innerHTML = `<div class="muted">${esc(t("No recent articles pass these gates yet — loosen the gates or collect more."))}</div>`;
          return;
        }
        box.innerHTML = arts.map(a => {
          const src = (a.source || {});
          const date = ooIsoDate(a.created_at);
          const meta = [esc(src.name || src.domain || "") + ooFetchedOffSiteNote(a), esc(date)].filter(Boolean).join(" · ");
          // REAL substance figures (counts, never a score): word count (flagged when the
          // language is unsegmented, where word_count is meaningless) + cited sources.
          const wc = (a.word_count != null && !a.unsegmented)
            ? `${esc(fmtNum(a.word_count))} ${esc(t("words"))}` : "";
          const cs = `${esc(fmtNum(a.cited_sources || 0))} ${esc(t("cited sources"))}`;
          const chan = src.source_type ? `<span class="pill">${esc(homeChannelLabel(src.source_type))}</span>` : "";
          const facts = [wc, cs].filter(Boolean).join(" · ");
          // Spread honesty (anti-false-triangulation): count DISTINCT OTHER outlets that
          // ran the same story (the backend's deduped `also_reported_by`, which excludes
          // the survivor's own outlet re-posting) — NEVER the raw duplicates_collapsed,
          // which would overstate independent confirmation. Absent when no OTHER outlet.
          const others = (a.also_reported_by || []).length;
          const also = others > 0
            ? ` <span class="muted">— ${esc(_tfn("also reported by {n} more", { n: String(others) }))}</span>` : "";
          // The LOCAL reader first (invariant #6), as the Recent panel does: the row used
          // to open the external original while its hover said "offline stored copy".
          return `<div class="home-recent-row"><a href="/api/articles/${encodeURIComponent(a.id)}/view" target="_blank" rel="noopener" title="${esc(t("offline stored copy"))}">${esc(a.title || t("(untitled)"))}</a>`
            + (meta ? ` <span class="muted">— ${meta}</span>` : "")
            + `<div class="muted small" style="margin-top:2px">${chan} ${facts}${also}</div></div>`;
        }).join("")
          + `<div class="hint muted" style="font-size:11px;margin-top:6px">${ooSaidHtml(d, "caveat")}</div>`;
      }
    }
    // Populate a Latest facet <select> once (preserving the current selection), an "all"
    // default first then each option with its article count. Idempotent: repopulates so a
    // growing corpus surfaces new channels/tags, but keeps what the user picked.
    function _fillLatestFacet(sel, allLabel, opts) {
      if (!sel) return;
      const cur = sel.value;
      const parts = [`<option value="">${esc(allLabel)}</option>`];
      opts.forEach(o => { if (o.v) parts.push(`<option value="${esc(o.v)}">${esc(o.label)} (${esc(String(o.n))})</option>`); });
      sel.innerHTML = parts.join("");
      if (cur && opts.some(o => o.v === cur)) sel.value = cur;
    }
    // Home "By channel" (wave 4 I / GET /api/insights/source-types): the content-provenance
    // facet — article counts per ASSERTED content channel (news/newsletter/wiki/statistics/
    // law/market/discovery/untyped), a descriptive fact known by construction, NEVER a
    // quality score. Clicking a channel opens the analysis window over EXACTLY that
    // channel's articles: /api/articles?source_type= resolves the id set, which every
    // analysis subtab honours (openAnalysisForIds), so the whole corpus narrows honestly
    // by channel using only endpoints that already exist. Hidden when the corpus has no
    // channels (Home is never blank-and-silent).
    // THE FETCH HALF. The payload is CACHED because the render half below composes a
    // sentence out of a tf() frame plus measured numbers, and a composed text node is
    // one the i18n DOM walker can never match against its English key -- the
    // frozen-locale class. MEASURED here (Chromium, S04-14 session 2): booting in `en`
    // and switching to `ar` with the top-bar switcher left "24 articles across 1
    // channels" in English while every string around it translated; booting straight
    // into `ar` rendered it correctly, which is the tell that the defect is the missing
    // REPAINT and not the render. Registered in app-boot.js's ONE `oo:langchange`
    // listener, and split this way so that repaint costs no request -- the switch must
    // never ask the backend anything behind the reader.
    let _homeChannelsPayload = null;
    // A channel's NAME for the reader, keyed x12; the raw `source_type` stays the value
    // every filter and click uses. The chips printed the raw codes ('news', 'hazard',
    // 'legal') in every locale while the hint above them named the channels in the
    // reader's language, so one panel spoke two vocabularies (re-walk U-8). The keys are
    // the types the app's own ingest paths assign plus the catalog's; a type this map
    // does not know is shown as the code itself -- data, never a guessed name.
    const HOME_CHANNEL_LABELS = {
      news: "News", newsletter: "Newsletters", legal: "Legal", law: "Law",
      hazard: "Hazards", wiki: "Wiki", wikipedia: "Wikipedia", statistics: "Statistics",
      document: "Documents", cited: "Cited sources", unknown: "Unknown type", untyped: "Untyped",
      broadcaster: "Broadcasters", "scientific-journal": "Scientific journals",
      magazine: "Magazines", gazette: "Gazettes", stock_exchange: "Stock exchanges",
      "wire-agency": "Wire agencies", investigative: "Investigative outlets",
      commodity: "Commodities", "government-primary": "Government (primary)",
      financial: "Financial", "academic-research": "Academic research",
      scientific: "Scientific", ip: "Intellectual property", "fact-checker": "Fact-checkers",
      geopolitical: "Geopolitical", technology: "Technology", "think-tank": "Think tanks",
      case_law: "Case law", blog: "Blogs", religious: "Religious", institution: "Institutions",
      igo: "Intergovernmental organisations", "ngo-civil-society": "NGOs and civil society",
      "data-portal": "Data portals", "financial-data": "Financial data",
    };
    function homeChannelLabel(code) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const k = String(code == null ? "" : code);
      const name = Object.prototype.hasOwnProperty.call(HOME_CHANNEL_LABELS, k.toLowerCase())
        ? HOME_CHANNEL_LABELS[k.toLowerCase()] : null;
      return name ? t(name) : k;
    }
    async function loadHomeChannels() {
      const panel = $("home-channels-panel"), box = $("home-channels");
      if (!panel || !box) return;
      try {
        _homeChannelsPayload = await api("/api/insights/source-types");
        _renderHomeChannels();
      } catch (e) { _homeChannelsPayload = null; panel.hidden = true; box.innerHTML = ""; }
    }
    // THE RENDER HALF: pure, reads only the cached payload, so `oo:langchange` can call
    // it as often as it likes. Returns quietly when nothing has been fetched yet.
    function _renderHomeChannels() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const panel = $("home-channels-panel"), box = $("home-channels");
      if (!panel || !box) return;
      const d = _homeChannelsPayload;
      if (!d) return;
      {
        const facets = (d.facets || []).filter(f => (f.articles || 0) > 0);
        if (!facets.length) { panel.hidden = true; box.innerHTML = ""; return; }
        panel.hidden = false;
        // A bare count cannot answer "is this channel most of my corpus or a rounding
        // error?", so each chip carries its SHARE and the denominator is stated once
        // above them. Article.source_id is NOT NULL and the facet excludes quarantined
        // articles exactly as the browse path does, so the facets really do sum to the
        // corpus this share is a share OF -- an unstated denominator is the usual way a
        // percentage lies. Shares are shown BESIDE the counts, never instead: the raw
        // number is what the reader checks the percentage against.
        //
        // Deliberately NOT a waffle, and not a second bar view either. The project's own
        // chart framework prescribes sorted bars for part-to-whole and never mentions a
        // waffle at all; `_ooShareBars` already implements that form -- but its rows are
        // not clickable, and these chips open the channel's corpus (openChannelCorpus).
        // Replacing them would trade a working tool for a prettier read of the same
        // numbers, so the shares come to the chips instead.
        const total = facets.reduce((s, f) => s + (f.articles || 0), 0);
        const pct = (n) => (total > 0 ? (n / total * 100) : 0);
        // Below 0.5% a rounded share reads as "0%", which looks like nothing rather than
        // like a little; "<1%" says small without claiming a precision the rounding lost.
        const share = (n) => (pct(n) >= 0.5 ? Math.round(pct(n)) + "%" : "<1%");
        const totalLine = (window.OOI18N && OOI18N.tf)
          ? OOI18N.tf("{n} articles across {k} channels", {n: fmtNum(total), k: facets.length})
          : `${fmtNum(total)} articles across ${facets.length} channels`;
        // Each chip's hover names ITS channel and the raw type it filters on, from the
        // same map as its label, so the two cannot drift apart again (U-8).
        const tfr = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        const hover = (f) => tfr("{channel}: the channel its sources assert (source type “{code}”), never a quality score. Click to explore its articles.",
          {channel: homeChannelLabel(f.source_type), code: f.source_type});
        box.innerHTML = `<div class="hint muted" style="margin-bottom:4px">${esc(totalLine)}</div>`
          + `<div style="display:flex;gap:6px;flex-wrap:wrap">` + facets.map(f =>
          `<button class="chip" data-on-click="openChannelCorpus(${esc(JSON.stringify(f.source_type))})" title="${esc(hover(f))}" data-i18n-dyn>${esc(homeChannelLabel(f.source_type))} <span class="muted">${esc(fmtNum(f.articles))} · ${esc(share(f.articles))}</span></button>`).join("")
          + `</div>`;
      }
    }
    // Open the analysis window over exactly one content channel's articles. Resolves the
    // channel to an explicit id set through /api/articles?source_type= (the endpoint that
    // supports the filter) then hands it to openAnalysisForIds, so ALL analysis subtabs
    // (keywords / WWW / mindmap / …) narrow to the channel — not just the article list.
    async function openChannelCorpus(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const d = await api("/api/articles?source_type=" + encodeURIComponent(st) + "&limit=1000");
        const ids = (d.results || []).map(a => a.id).filter(Boolean);
        if (!ids.length) { toast(t("No articles for this channel yet.")); return; }
        openAnalysisForIds(ids, t("Channel: {c}").replace("{c}", () => homeChannelLabel(st)));
      } catch (e) { toast((e && e.message) || String(e), "err"); }
    }
    // Home "Most recent by tag" (item #36 / Home helicopter view): a recency LENS onto the
    // corpus, never a reweighting — newest-first by the article's PUBLISHED date among sources
    // carrying a chosen source tag. REDUNDANT by design (every title deep-links to the offline
    // stored reader, invariant #6). Reuses /api/sources/facets (the tag list) + /api/articles
    // (tags + sort_by=date). Hidden until it has a tag + articles so Home is never blank-and-
    // silent (the Briefing still renders below).
    async function loadHomeRecent() {
      const panel = $("home-recent-panel"), sel = $("home-recent-tag");
      if (!panel || !sel) return;
      try {
        const f = await api("/api/sources/facets");
        // Subject tags first: a `via:<origin>` tag names the LIST a source came from, not what
        // it covers, and "via:curated" was what a new reader saw selected here (lane N walk,
        // 2026-11-13). The via: tags stay in the list, after the others (ordering, never
        // exclusion), and a reader's own pick of one is kept below.
        const _isVia = (k) => String(k).indexOf("via:") === 0;
        const tags = (f.tags || []).filter(x => x && x.key)
          .slice(0, 20).sort((a, b) => (_isVia(a.key) ? 1 : 0) - (_isVia(b.key) ? 1 : 0));
        if (!tags.length) { panel.hidden = true; return; }
        const cur = sel.value;
        sel.innerHTML = tags.map(x => `<option value="${esc(x.key)}">${esc(x.key)} (${x.n})</option>`).join("");
        sel.value = (cur && tags.some(x => x.key === cur)) ? cur : tags[0].key;
        await loadHomeRecentList(sel.value);
      } catch (e) { panel.hidden = true; }
    }
    // THE LAST ROWS READ, so a LANGUAGE SWITCH repaints the list without a request. Its
    // empty-state line and link hovers are written with t() in the reader's language,
    // and the DOM walker records a node's FIRST-SEEN text as "the English": a line
    // painted in French was then looked up as a key in every later language and stayed
    // French in ar, zh and en (re-walk T-3). Null until a read lands, and after a failed
    // one, whose message is the server's own words and has nothing to repaint.
    let _homeRecentLast = null;
    async function loadHomeRecentList(tag) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const panel = $("home-recent-panel"), box = $("home-recent");
      if (!panel || !box) return;
      if (!tag) { panel.hidden = true; return; }
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // held until the rows land (row 367)
      try {
        const q = "/api/articles?tags=" + encodeURIComponent(tag) + "&sort_by=date&sort_dir=desc&limit=8";
        const d = await api(q);
        _homeRecentLast = {rows: d.results || []};
        _renderHomeRecent();
      } catch (e) {
        _homeRecentLast = null;
        // home-recent-panel-hidden-on-error (P1): both SUCCESS paths above clear
        // `hidden`, but this catch branch set an honest error message into the
        // panel's own box while leaving the panel itself hidden -- the message was
        // written but never shown. The panel must render its error the same way it
        // renders any other outcome.
        box.innerHTML = `<div class="muted">${esc(e && e.message || e)}</div>`;
        panel.hidden = false;
      }
    }
    // THE RENDER HALF: reads only the cached rows, so `oo:langchange` (app-boot.js) can
    // call it freely. Returns quietly when nothing has been read yet.
    function _renderHomeRecent() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const panel = $("home-recent-panel"), box = $("home-recent");
      const rows = _homeRecentLast && _homeRecentLast.rows;
      if (!panel || !box || !rows) return;
      if (!rows.length) { box.innerHTML = `<div class="muted">${esc(t("No articles for this tag yet."))}</div>`; panel.hidden = false; return; }
      box.innerHTML = rows.map(a => {
        const meta = [esc(a.source || "") + ooFetchedOffSiteNote(a), ooArticleDateHtml(a)].filter(Boolean).join(" · ");
        return `<div class="home-recent-row"><a href="/api/articles/${a.id}/view" target="_blank" rel="noopener" title="${esc(t("offline stored copy"))}">${esc(a.title || t("(untitled)"))}</a>`
          + (meta ? ` <span class="muted">— ${meta}</span>` : "") + `</div>`;
      }).join("");
      panel.hidden = false;
    }
    // Home "Trending now" glance (UI rethink, Home → helicopter view). Compact +
    // REDUNDANT by design: the past-week RISING keywords (the disclosed window-vs-
    // baseline RATE — never a score), each a chip that deep-links to its own
    // analysis window; a small honest sparkline rides along (dashChartSvg: line
    // when dense, Item-Y bars when sparse). The panel HIDES when nothing is
    // trending yet (Home is never blank-and-silent — the Briefing still renders);
    // "More in Insights →" deep-links to the canonical Trends view. Reuses
    // /api/insights/trending-windows + dashChartSvg; no new backend, no new poll.
    let _homeTrendTerms = [], _homeTrendCaveat = "";   // stash for enlargeHomeTrend(i)
    // The UI language the stash was TRANSLATED for (its rows carry that language's
    // translations), so a re-render never paints it under another language's tags.
    let _homeTrendLang = "";
    // The trends call is the one Home poll that can cost a whole-corpus scan, so its failures back IT off, on top of
    // the client-wide ladder in app-core.js. That ladder counts refusals inside a 60 s window, and a statement
    // deadline is 60 s: every 503 had left the window before the next one arrived, the factor stayed 1, and one
    // install asked the same question 533 times in a session (362 of them 503). Here the gap doubles from the 15 s
    // tick with each consecutive deadline refusal (or partial answer: the server stopped the scan short) and returns
    // to the tick the moment a full answer arrives. The ceiling is how long the strip may go without even a try.
    // Only those two count: a call that never got an answer (the server restarting, a dropped connection) or a render
    // exception carries no HTTP status and says nothing about the scan, so it must not stretch the gap.
    const _HOME_TRENDS_BASE_MS = 15000;   // LIVE.home.ms
    const _HOME_TRENDS_MAX_MS = 600000;
    let _homeTrendsFails = 0, _homeTrendsNextAt = 0;
    function homeTrendsDue(now) { return now >= _homeTrendsNextAt; }
    function homeTrendsNoteResult(full, now, status) {   // status: an HTTP status, or "partial" for a partial answer
      if (full) { _homeTrendsFails = 0; _homeTrendsNextAt = 0; return; }
      if (status !== 503 && status !== "partial") return;   // only a deadline refusal or a partial answer counts
      _homeTrendsFails += 1;
      _homeTrendsNextAt = now + Math.min(_HOME_TRENDS_MAX_MS, _HOME_TRENDS_BASE_MS * Math.pow(2, _homeTrendsFails));
    }
    function homeTrendsBackoff() {   // for the node harness and diagnostics; no score
      return {fails: _homeTrendsFails, next_at: _homeTrendsNextAt, base_ms: _HOME_TRENDS_BASE_MS, max_ms: _HOME_TRENDS_MAX_MS};
    }
    // Row 546 (R879): how the NEXT loadHomeTrends() call reads, taken and cleared by it: "now" is the one read the
    // not-read block's button asks for, the one call here that is not marked polled (while the re-index window is
    // open api() issues no polled keyword read, R879 (3)); null is the ordinary, polled read.
    let _homeTrendsMode = null;
    function loadHomeTrendsNow() { _homeTrendsMode = "now"; return loadHomeTrends(); }
    async function loadHomeTrends() {
      const mode = _homeTrendsMode; _homeTrendsMode = null;
      const now = mode === "now";
      const panel = $("home-trends-panel"), box = $("home-trends");
      if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const lang = uiLangCode();
        const path = "/api/insights/trending-windows?limit=4&series_top=4" + tgtLangParam();
        const d = await api(now ? ooReadNowPath(path) : path, {polled: !now});
        homeTrendsNoteResult(!d.partial, Date.now(), "partial");
        const wk = (d.windows || []).find(w => w.label === "7d") || (d.windows || [])[0];
        // "Trending" means RISING. The server ranks by growth but does not cut at 1, so on a
        // flat or young corpus a falling term was listed under this title as "↑0.6×" (found by
        // the other-tabs lane, 2026-11-13). A row whose growth IS a ratio is shown only above
        // 1; a row with no baseline to divide by (growth_is_ratio false, worded by
        // growthFallback) is new, which is rising, and stays.
        const terms = ((wk && wk.terms) || []).filter(x =>
          !(typeof growthIsRatio === "function" && growthIsRatio(x) === true && !(Number(x.growth) > 1)));
        if (!terms.length) {
          _homeTrendTerms = []; _homeTrendCaveat = "";
          if (d.partial && d.caveat) {
            // Not computed is not "nothing is trending": say so where the strip would be (the server's own words).
            _homeTrendCaveat = d.caveat;
            if (panel) panel.hidden = false;
            ooLiveHtml(box, () => `<div class="hint muted" role="status" style="font-size:12px">${esc(t(d.caveat))}</div>`);
          } else { if (panel) panel.hidden = true; box.innerHTML = ""; }
          _homeTrendLang = lang;
          // The compact Overview row reads the same stash: without this it kept the previous
          // poll's chips once every term was filtered out (now common, as falling ones are).
          _renderOverviewTrends(); _syncHomeSubtabs();
          return;
        }
        if (panel) panel.hidden = false;
        const _hw = wk && wk.series_window;   // the axis the server sliced these against
        _homeTrendTerms = terms;              // stash so enlargeHomeTrend(i) needs no refetch
        _homeTrendCaveat = d.caveat || "";
        _homeTrendLang = lang;
        // Held (row 367). These rows carry the translations of the language they were read for, so under
        // another language the hold keeps what it drew (M8's guard, as _renderOverviewTrends) and the re-read
        // a switch starts (app-corpus.js) draws the new language over it; under the same language it redraws.
        let drawn = "";
        ooLiveHtml(box, () => {
          if (drawn && lang !== uiLangCode()) return drawn;
          const cards = terms.map((x, i) => {
            // PRH-31: the axis is the window the server sliced the series against,
            // never the points' own span — a series that omits its zero days would
            // otherwise render day 1 and day 5 adjacent.
            const spark = Array.isArray(x.series)
              ? dashChartSvg(x.series.map(p => ({observed_on: p.date, price: p.count})), "",
                             _hw ? {t0: _hw.start, t1: _hw.end} : {})
              : "";
            // Click-to-enlarge into the interactive ooChart (invariant #16), matching
            // the Insights Trends UX — the daily series is already in the payload.
            const enlarge = Array.isArray(x.series)
              ? `<button class="ghost tiny" style="margin-inline-start:auto" data-on-click="enlargeHomeTrend(${i})" title="${esc(t("Enlarge the chart"))}" aria-label="${esc(t("Enlarge the chart"))}">⛶</button>`
              : "";
            return `<div style="flex:1;min-width:180px;padding:6px;border:1px solid var(--border);border-radius:8px">
              <div style="display:flex;align-items:baseline;gap:6px">
                <a href="#" data-on-click='openAnalysisFor(${esc(JSON.stringify(x.term))});return false' title="${esc(t("Open this keyword's own analysis window"))}">${kwLabelHtml(x, {inLink: true})}</a>${kwQidHtml(x)}
                <span class="muted" style="font-size:12px">${esc(growthFallback(x) || trendRateText(x, {short: true}))}</span>${enlarge}
              </div>${spark}${ooUndatedMark(x.undated)}</div>`;
          }).join("");
          return (drawn = `<div style="display:flex;gap:8px;flex-wrap:wrap">${cards}</div>`
            + `<div class="hint muted" style="font-size:11px;margin-top:6px">${ooSaidHtml(d, "caveat")}</div>`);
        });
        _renderOverviewTrends();   // the compact row folded into Overview (ruling 7a)
        _syncHomeSubtabs();
      } catch (e) {
        if (e && e.notRead) {
          // Row 546 (R879): the note, the not-read line and one button; a read that was not issued (the window open)
          // leaves a block already drawn as it is, so a read its button started is never offered twice.
          if (e.skipped && box.querySelector(".oo-not-read")) return;
          _homeTrendTerms = []; _homeTrendCaveat = "";
          if (panel) panel.hidden = false;
          ooNotReadPaint(box, e.rebuilding, () => loadHomeTrendsNow());
          _renderOverviewTrends(); _syncHomeSubtabs();
          return;
        }
        homeTrendsNoteResult(false, Date.now(), e && e.status);
        if (e && e.status === 503 && e.message) {
          // A 503 is the server SAYING why it did not compute this (a scan paused on purpose, the statement deadline):
          // show its words where the strip would be, never an empty panel that reads as "nothing is trending".
          if (panel) panel.hidden = false;
          box.innerHTML = `<div class="hint muted" role="status" style="font-size:12px">${esc(e.message)}</div>`;
        } else {
          if (panel) panel.hidden = true; box.innerHTML = "";
        }
        _renderOverviewTrends(); _syncHomeSubtabs();
      }
    }
    // Enlarge a Home "Trending now" sparkline into the interactive ooChart (invariant
    // #16). The daily series is already in the stashed payload — no extra fetch.
    // Global (reached from the inline onclick, matching the card's local convention).
    function enlargeHomeTrend(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const x = _homeTrendTerms[i];
      if (!x || !Array.isArray(x.series)) return;   // defensive: nothing to enlarge
      chartEnlarge(x.term, [{label: x.term, labelIsData: true, unit: t("mentions"),
        points: x.series.map(p => ({t: p.date, v: p.count}))}],
        [_homeTrendCaveat || "", ooUndatedText(x.undated)].filter(Boolean).join(" "), {titleIsData: true});  // R853
    }
    // Home severity alert strip (info / watch / urgent) — GET /api/signals/alerts, LOCAL,
    // no network (reads the cached hazard snapshot; a producer NEVER fetches). Compact +
    // honest: 'urgent' is ONLY a provider-declared RED hazard (we never promote a magnitude
    // band); every alert states its provider + the snapshot's staleness ("silence is not
    // safety"); the method + caveat are VISIBLE (invariant #23). Watch/convergence article
    // sets open the exact corpus (openAnalysisForIds); a hazard URL is external so it goes
    // through extLink (the confirm popup, invariant #7). The panel HIDES when there is
    // nothing (Home is never blank-and-silent — the Briefing still renders below).
    async function loadHomeAlerts() {
      const panel = $("home-alerts-panel"), box = $("home-alerts");
      if (!box) return;
      try {
        const d = await api("/api/signals/alerts");
        // S3.1: a scan still running is NOT "no alerts". It reports building:true
        // and OMITS every measured field, so this branch must come before the
        // total check -- `!d.total` on an absent total would hide the panel and
        // a computing corpus would look like a quiet one.
        if (d && d.building) {
          if (panel) panel.hidden = false;
          _homeAlertsLast = "building";
          _renderHomeAlerts(_homeAlertsLast);
          return;
        }
        _homeAlertsLast = null;
        if (!d || !d.total) { if (panel) panel.hidden = true; box.innerHTML = ""; return; }
        if (panel) panel.hidden = false;
        _homeAlertsLast = d;
        _renderHomeAlerts(d);
      } catch (e) { _homeAlertsLast = null; if (panel) panel.hidden = true; box.innerHTML = ""; }
    }
    // WHAT THE STRIP LAST DREW (row 367): a payload, "building" for the scan-still-running line, or null when it
    // drew nothing. Its tier names, notes and hovers are written with t() at render time, so a language switch
    // redraws them from here (app-boot.js's ONE oo:langchange listener) -- never a fetch, nothing for an empty strip.
    let _homeAlertsLast = null;
    function repaintHomeAlerts() { if (_homeAlertsLast) _renderHomeAlerts(_homeAlertsLast); }
    // Item 3 (field-feedback A6, ruled): a distinct glyph per hazard TYPE (never a
    // score/severity encoding -- purely a scannability aid), "⚠" for an unlisted type.
    const HAZARD_GLYPH = {
      earthquake: "◉", cyclone: "🌀", flood: "≈", volcano: "🌋",
      drought: "☀", wildfire: "🔥", tsunami: "〰",
    };
    // The hazard TYPE IN WORDS. A glyph alone is not deducible by someone seeing
    // it for the first time — the maintainer's report (2026-08-01, ruling 4) was
    // that opening an earthquake's detail never says it IS an earthquake. Every
    // hazard render states the type in words, translated; an unlisted type falls
    // back to the provider's own raw string rather than inventing a name.
    const HAZARD_TYPE_KEYS = {
      earthquake: "Earthquake", cyclone: "Cyclone", flood: "Flood", volcano: "Volcano",
      drought: "Drought", wildfire: "Wildfire", tsunami: "Tsunami",
    };
    function hazardTypeLabel(type) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const raw = String(type || "").trim().toLowerCase();
      if (!raw) return t("Hazard");
      return HAZARD_TYPE_KEYS[raw] ? t(HAZARD_TYPE_KEYS[raw]) : String(type);
    }
    // The provider's magnitude, always labelled as the BAND it is. "M6.8 · strong"
    // is a measurement of size, never a statement about consequences — which is
    // exactly why a magnitude is never promoted into an urgency tier.
    function hazardMagLabel(h) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (h.magnitude == null) return "";
      const band = h.band ? ` <span class="muted">· ${esc(t(h.band))}</span>` : "";
      return `<b>M${esc(fmtNum(h.magnitude, 1))}</b>${band} · `;
    }
    // The compact hazard strip item: type glyph, real magnitude (never fabricated),
    // place, RELATIVE date (the stored "time" field, finally rendered -- it used to
    // be fetched and dropped), and TWO deep links: the World map (centred on the
    // event) and the internal article (once ingested; absent until then, never a
    // broken link). The tier dot is the existing per-tier pill above the list.
    function _hazardStripItem(h) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const glyph = HAZARD_GLYPH[h.type] || "⚠";
      const kind = `<span class="haz-kind">${esc(hazardTypeLabel(h.type))}</span> · `;
      const mag = hazardMagLabel(h);
      const place = esc(h.place || h.title || h.type || "");
      // Row 500 (R863): a GDACS time is the provider's own string with no zone. It is read as UTC, because GDACS's
      // own RSS feed labels its dates GMT, and the hover says so. A value that carries a Z or an offset keeps that
      // zone (USGS times always do). Same reading as ooServerTime, so the strip passes no asGiven.
      const whenNote = (h.time && typeof ooTimeIsZoneless === "function" && ooTimeIsZoneless(h.time))
        ? ` title="${esc(t("GDACS gives this time with no time zone. It is read as UTC, because GDACS's own RSS feed (gdacs.org/xml/rss_7d.xml) labels its dates GMT."))}"`
        : "";
      const when = h.time ? esc(fmtAgo(h.time)) : "";
      // A grouped entry is ONE event two providers both reported — a deduction
      // from coordinates and time, labelled as such, never presented as a
      // provider statement. Both providers are named.
      const provs = (h.providers && h.providers.length) ? h.providers : (h.source ? [h.source] : []);
      const prov = provs.length
        ? ` <span class="muted">${esc(t("via {p}").replace("{p}", () => provs.join(" + ")))}</span>`
        : "";
      const grouped = h.grouped
        ? ` <span class="pill tiny" title="${esc(t("Same hazard type, within 0.5° and 2 hours — a deduced grouping of two providers' reports of one event, never a merge of the stored records."))}">${esc(t("grouped"))}</span>`
        : "";
      const mapBtn = (typeof h.lat === "number" && typeof h.lon === "number")
        ? ` <button class="ghost tiny" data-on-click="openWorldMapAt(${h.lat}, ${h.lon}, ${esc(JSON.stringify(h.time || null))}, ${h.article_id != null ? h.article_id : "null"})" title="${esc(t("Open on the World map"))}">🗺</button>`
        : "";
      const artLink = (h.article_id != null)
        ? ` <a href="/api/articles/${h.article_id}/view" target="_blank" rel="noopener" class="ghost tiny" title="${esc(t("Open the local article"))}">📄</a>`
        : "";
      const srcLink = (h.url && /^https?:\/\//i.test(h.url)) ? " " + extLink(h.url, t("source ↗")) : "";
      return `<li class="alert-hazard-item${h.major ? " haz-major" : ""}">${glyph} ${kind}${mag}${place}`
        + `${when ? ` <span class="muted"${whenNote}>· ${when}</span>` : ""}${prov}${grouped}${mapBtn}${artLink}${srcLink}</li>`;
    }
    function _renderHomeAlerts(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("home-alerts"); if (!box) return;
      // S3.1: a scan still running is not "no alerts"; it says so, in the reader's language.
      if (d === "building") { box.innerHTML = `<div class="muted">${esc(t("Checking for alerts…"))}</div>`; return; }
      const TIER_LABEL = { urgent: t("Urgent"), watch: t("Watch"), info: t("Info") };
      const TIER_CLASS = { urgent: "err", watch: "warn", info: "" };
      // The DISPLAY floor (2026-08-01 rulings 1-2). The backend already ordered
      // each tier by the provider's own facts and marked which entries clear the
      // floor; the strip shows those first, capped, and collapses the rest into
      // ONE line that opens the World map. Nothing is removed: every hazard is
      // still in this payload, on the map, and behind "Open corpus" — which is
      // what makes a floor honest rather than a silent exclusion.
      const cap = Math.max(1, Number(d.strip_cap) || 5);
      const blocks = ["urgent", "watch", "info"].map(tier => {
        const T = (d.tiers || {})[tier];
        if (!T || !T.count) return "";
        const items = [];
        const hz = T.hazards || [];
        const major = hz.filter(h => h.major);
        const shown = major.length ? major.slice(0, cap) : hz.slice(0, cap);
        const hidden = hz.length - shown.length;
        shown.forEach(h => items.push(_hazardStripItem(h)));
        if (hidden > 0) {
          const note = major.length
            ? t("{n} more, below the M{m} display floor — open the World map")
            : t("{n} more — open the World map");
          items.push(`<li class="alert-more"><button class="ghost tiny" data-on-click="openWorldMapHazards()">`
            + esc(note.replace("{n}", () => String(hidden))
                     .replace("{m}", () => fmtNum(d.major_min_magnitude != null ? d.major_min_magnitude : 6, 1)))
            + ` →</button></li>`);
        }
        (T.watches || []).forEach(w => {
          const nm = esc(w.name || w.query || "");
          const n = (w.n_articles != null) ? ` <span class="muted">${esc(String(w.n_articles))} ${esc(t("articles"))}</span>` : "";
          // Row 1138: past 5,000 matches "Open corpus" holds the latest-ingested 5,000 of this count.
          const capNote = !w.ids_capped ? ""
            : (w.n_opened > 0
              ? ` <span class="muted">(${esc(_tfn("opens the latest {n} ingested", { n: fmtNum(w.n_opened, 0) }))})</span>`
              : ` <span class="muted">(${esc(t("none of its articles are among those the tier opens"))})</span>`);
          items.push(`<li>${nm}${n}${capNote}</li>`);
        });
        (T.convergences || []).forEach(c => {
          const pl = [c.place || "", c.place_country || ""].filter(Boolean).map(esc).join(", ");
          const meta = ` <span class="muted">${esc(String(c.distinct_sources || 0))} ${esc(t("sources"))} · ${esc(String(c.n_articles || 0))} ${esc(t("articles"))}</span>`;
          items.push(`<li>${pl}${meta}</li>`);
        });
        // Row 502: the tier counts every convergence the scan found; the list shows the first few.
        const convMore = (Number(T.convergences_total) || 0) - (T.convergences || []).length;
        if (convMore > 0) {
          items.push(`<li class="alert-more muted">${esc(_tfn("{n} more space-time convergences are counted here but not listed.", { n: String(convMore) }))}</li>`);
        }
        const open = (Array.isArray(T.article_ids) && T.article_ids.length)
          ? ` <button class="ghost tiny" data-on-click="openAnalysisForIds(${esc(JSON.stringify(T.article_ids))}, ${esc(JSON.stringify(TIER_LABEL[tier]))})">${esc(t("Open corpus"))} ↗</button>`
            // Row 1138: the analysis window opens the first 5,000 ids, and the server lists them newest first.
            + (T.article_ids.length > 5000
              ? ` <span class="muted">(${esc(_tfn("opens the latest {n} ingested", { n: fmtNum(5000, 0) }))})</span>`
              : "")
          : "";
        return `<div class="alert-tier"><span class="pill ${TIER_CLASS[tier]}">${esc(TIER_LABEL[tier])} · ${esc(String(T.count))}</span>${open}<ul>${items.join("")}</ul></div>`;
      }).join("");
      // Hazard-snapshot staleness (silence is not safety): state the age + stale flag, or
      // that there is no local snapshot at all.
      let stale;
      if (d.hazards_available) {
        const age = (d.hazards_age_hours != null) ? " (" + esc(_tfn("{h}h old", { h: Math.round(d.hazards_age_hours) })) + ")" : "";
        const asof = d.hazards_as_of ? esc(ooIsoDateTime(d.hazards_as_of)) : "—";
        // Row 1051: a feed that failed at the last refresh keeps its earlier records; say which, and from when.
        const kept = (Array.isArray(d.hazards_kept_feeds) ? d.hazards_kept_feeds : []).map((k) => " · " + esc(k.fetched_at
          ? _tfn("{feed} failed at the last refresh; its records are from {date}", { feed: String(k.feed || ""), date: ooIsoDateTime(k.fetched_at) })
          : _tfn("{feed} failed at the last refresh; none of its records are shown", { feed: String(k.feed || "") }))).join("");
        stale = `<span class="hint">${ooLabelHtml(esc(t("Hazard snapshot")), asof + age)}${d.hazards_stale ? " · " + esc(t("stale")) : ""}${kept}</span>`;
      } else {
        stale = `<span class="hint">${esc(t("No local hazard snapshot — silence is not safety."))}</span>`;
      }
      // Caveat VISIBLE by default (#23); the method rides the #oo-tip hover (the "how").
      const caveat = d.caveat ? `<div class="card-caveat" title="${esc(ooSaidText(d, "method"))}">${ooSaidHtml(d, "caveat")}</div>` : "";
      box.innerHTML = `<div class="phead"><h2>${esc(t("Alerts"))}</h2><span class="sp"></span>${stale}</div>`
        + blocks + caveat;
    }
    // Live Home (the at-a-glance strip + briefing self-update; no Refresh button).
    // Only runs while Home is the active, visible tab (the LIVE registry). Cheap:
    // stats are server-cached ~30 s; the briefing feed re-renders ONLY when its
    // generated_at actually changes, so the user's card triage is never reset.
    async function refreshHomeLive() {
      // Awaited end-to-end so the LIVE single-flight guard covers the WHOLE Home chain
      // (under 429 backpressure a poll can outlast its 15 s interval; without this the
      // trailing trends/alerts would race the next tick).
      try { const s = await api("/api/database/stats", {polled: true}); renderHomeStats(s.counts, s); } catch (e) {}
      try { const sc = await api("/api/scheduler/status", {polled: true}); renderHomeStatus(sc.running); } catch (e) {}
      try {
        // Row 792: the poll sends the tag of the feed it holds; an unchanged feed comes back as a
        // 304 with no body and api() hands the held answer back, so the stamp below is unchanged too.
        const data = await api("/api/briefing?target_lang=" + encodeURIComponent(uiLangCode()),
          {polled: true, conditional: _briefCond});
        // THE FINGERPRINT CARRIES THE LOCALE. Since Q411 = a the card titles are
        // annotated per READER, but `generated_at` describes the server-side CACHE and is
        // byte-identical across a language switch -- so this guard would return early on
        // "unchanged" data and leave every card title in whichever locale painted it
        // first. That is the recorded payload-fingerprint defect, and the repair is the
        // recorded one: put the thing that changed into the key.
        const stamp = _briefStamp(data);
        if (stamp !== _lastBriefGen) renderBriefing(data);
      } catch (e) {}
      if (homeTrendsDue(Date.now())) { try { await loadHomeTrends(); } catch (e) {} }
      try { await loadHomeAlerts(); } catch (e) {}
    }

    // -- The Home briefing (triage cards) ----------------------------------- //
    // Cards are produced server-side from real analytics; this layer only renders
    // them and lets the user triage (dismiss / add to draft). It never computes a
    // verdict. The full method + caveat for every figure is one toggle away.
    let _briefCards = {};   // id -> card (so "Add to draft" has the full card)
    let _lastBriefGen = null;  // last rendered "generated_at|locale|stop markers" (live-refresh guard)
    const _briefCond = {};     // row 792: the last feed answer's text and its ETag, for api()'s `conditional`
    // The stop markers belong in the key: a refresh that kept the cached feed leaves
    // generated_at untouched, and a guard on that alone would never repaint the new line.
    function _briefStamp(data) {
      return String(data.generated_at || "") + "|" + uiLangCode()
        + "|" + (data.kept_reason || "") + "|" + (data.incomplete_reason || "")
        + (Array.isArray(data.stopped_producers) && data.stopped_producers.length ? "|" + data.stopped_producers.join(",") : "");
    }

    async function loadBriefing(force) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const feed = $("briefing-feed");
      try {
        const data = await api("/api/briefing?target_lang=" + encodeURIComponent(uiLangCode())
          + (force ? "&force=true" : ""), {conditional: _briefCond});
        renderBriefing(data);
      } catch (e) {
        // AUDIT §4.2 (P0): the same api() bug that hit the stat strip above hit
        // this call too -- a malformed 200 never threw, so renderBriefing ran on
        // a raw string, `data.buckets` read undefined, and this panel printed
        // the "No Leads yet — that's expected on a young corpus" empty-corpus
        // copy over a real corpus with real cards. api() now throws on an
        // unreadable answer, so say the TRUE, distinct fact here, loudly, and
        // never fall through to renderBriefing's empty-corpus branch.
        feed.innerHTML = `<div class="card" role="alert" style="color:var(--err)">`
          + `<h4><span aria-hidden="true">⚠</span> `
          + esc(t("The briefing could not be read just now"))
          + `</h4><p class="sum">`
          + esc(t("That is not the same as an empty corpus — this is a read failure, not a sign your library is empty."))
          + `</p></div>`;
      }
    }

    async function refreshBriefing() {
      const btn = $("brief-refresh-btn");
      if (btn) { btn.disabled = true; btn.textContent = "Refreshing…"; }
      try { const data = await api("/api/briefing/refresh", {method:"POST"}); renderBriefing(data); toast("Briefing refreshed."); }
      catch (e) { toast(_failMsg("Could not refresh briefing: {error}", e), "err"); }
      finally { if (btn) { btn.disabled = false; btn.textContent = "Refresh"; } }
    }

    // -- Corpus maturity tier (descriptive STAGE, never a score) ------------ //
    // Calibrates how much weight the evidence cards deserve. The visible surface
    // keeps the stage word + the REAL "N articles · M days" present; an EARLY
    // corpus also shows the short "thin evidence" caveat inline. The long plain-
    // language explanation AND the exact thresholds live in the #oo-tip hover
    // (informed-consent layering, invariant #17). Numbers come from the backend;
    // the JS only formats — no second corpus-age definition lives here.
    function renderCorpusTier(ct) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("home-tier"); if (!el) return;
      if (!ct || !ct.tier) { el.hidden = true; el.innerHTML = ""; el.removeAttribute("title"); return; }
      const tier = ct.tier;
      const N = (x) => (typeof fmtNum === "function") ? fmtNum(x || 0, 0) : String(x || 0);
      const arts = N(ct.articles);
      const days = N(ct.age_days);
      const th = ct.thresholds || {};
      // The stage word (one of three constant labels — each keyed ×12).
      const stageLabel = t(tier === "early" ? "Early corpus"
        : tier === "established" ? "Established corpus" : "Developing corpus");
      // The real numbers, always shown beside the stage (constant unit labels keyed).
      const nums = `${arts} ${t("articles")} · ${days} ${t("days")}`;
      // What the stage MEANS (plain language) + the exact thresholds — the hover
      // long form. Built from keyed sentence fragments + the real numbers so the
      // bubble is translated ×12 by construction (i18n.t on each fragment).
      const meaning = t(tier === "early"
          ? "Early stage: the Leads rest on thin evidence — read them as first hints, not established patterns."
          : tier === "established"
          ? "Established stage: enough breadth and time for patterns to be more than a first hint — still descriptive, never a verdict."
          : "Developing stage: patterns are forming but the corpus is not yet broad or old enough to lean on heavily.");
      const rule = t("Stages are descriptive, from real corpus facts — never a score.") + " " +
        _tfn("Thresholds: early is below {a} articles or {d} days; established is at least {b} articles and {e} days; developing is in between.",
          { a: th.young_articles ?? 200, d: th.min_span_days ?? 14,
            b: th.established_articles ?? 1000, e: th.established_days ?? 90 });
      el.className = "corpus-tier tier-" + tier;
      // The #oo-tip hover re-reads this live-translated title (invariant #17).
      el.title = stageLabel + " — " + meaning + " " + rule;
      const caveat = (tier === "early")
        ? `<span class="tier-caveat">${esc(t("thin evidence — read with care"))}</span>` : "";
      el.innerHTML =
        `<span class="tier-badge">${esc(stageLabel)}</span>` +
        `<span class="tier-nums">${esc(nums)}</span>` + caveat;
      el.hidden = false;
    }

    function renderBriefing(data) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      _briefCards = {};
      renderCorpusTier(data.corpus_tier);
      // Same key shape as the guard that reads it, or the two describe different
      // things and the guard never matches (a repaint on every poll) or never
      // misses (a repaint on none).
      _lastBriefGen = _briefStamp(data);
      const feed = $("briefing-feed");
      const gen = $("brief-generated");
      if (gen) gen.textContent = data.generated_at ? (t("updated") + " " + fmtDateTime(data.generated_at)) : "";
      // R685: dismissed Leads can all come back from here (POST /api/briefing/dismissed/clear).
      if (typeof ooPaintBriefDismissed === "function") ooPaintBriefDismissed(data.dismissed_count);
      // Recompute now runs OFF the request thread (field test 2026-06-24: Home froze on
      // "Loading the briefing…" at 60K). While a background refresh runs we show a real
      // progress bar and re-poll until cards land; if we already have (stale) cards we
      // keep showing them under a slim "updating…" banner so Home is never blank.
      const refreshing = !!(data.refreshing || data.building);
      if (refreshing) _scheduleBriefRepoll(); else _cancelBriefRepoll();
      // The last refresh stopped early (diagnostics rank 4): say whether cards are missing
      // from this feed or whether this is the previous feed, and why -- a short or old feed
      // must not read as a complete, current one. Absent when the last refresh finished.
      const stopWhy = (r) => (r === "memory_short" ? t("the machine was short of memory")
        : r === "wal_pinned" ? t("the database's log file had grown too large") : t("it ran out of time"));
      const stopNote = data.kept_reason
        ? tf("This is the previous feed: the last refresh stopped early because {why}.", {why: stopWhy(data.kept_reason)})
        : data.incomplete_reason
        ? tf("Some cards may be missing: the last refresh stopped early because {why}.", {why: stopWhy(data.incomplete_reason)})
        : "";
      // R666: card builders stopped at their time bound. Their cards are missing from THIS feed for as long as it is shown
      // (the list rides the cache), so the line stays until a refresh in which they finish. The names go in the hover.
      const stoppedKinds = Array.isArray(data.stopped_producers) ? data.stopped_producers.filter((x) => typeof x === "string") : [];
      const stoppedNote = stoppedKinds.length
        ? tf("Some kinds of card are missing: {n} card builders were stopped after {minutes} minutes so that the database's log file cannot fill the disk.",
            {n: stoppedKinds.length, minutes: Number(data.producer_deadline_min) || 10})
        : "";
      const stoppedTitle = stoppedKinds.length ? tf("Stopped card builders: {names}", {names: stoppedKinds.join(", ")}) : "";
      const banner = (refreshing ? briefProgressHtml(data, t) : "")
        + (stopNote ? `<p class="card-caveat" id="brief-stopped">${esc(stopNote)}</p>` : "")
        + (stoppedNote ? `<p class="card-caveat" id="brief-stopped-builders" title="${esc(stoppedTitle)}">${esc(stoppedNote)}</p>` : "");
      if (!data.buckets || !data.buckets.length) {
        if (refreshing) { feed.innerHTML = banner; return; }
        // The stop line stays above the empty-state frame: an empty feed from a refresh that
        // stopped early must not be read as "nothing to lead with".
        const stopLine = banner;
        // ONE frame, not nine fragments. This paragraph was nine text nodes, because
        // seven <b> Lead-type names cut it into pieces, and the i18n walker keys whole
        // text nodes -- so the connective prose ("As the corpus grows you'll see:", "on
        // tracked Wikipedia pages", "from offline discovery") could not be keyed at all
        // while the bold names could. Keying only what was keyable would have produced
        // an English sentence with translated words wedged into it: the mixed-language-
        // glance defect the ledger already records against this very tab. As a tf()
        // frame the whole sentence is one key, so its WORD ORDER belongs to the
        // translator -- which is the point, since the bold names do not sit in the same
        // place in every language.
        //
        // Each name is a LITERAL t("...") at its slot rather than a call through a
        // helper: the scanner reads source, so routing these through `_b(s) => t(s)`
        // would hide all seven from both gates again -- the greppability rule _failMsg
        // states in app-core.js.
        const b = (s) => `<b>${esc(s)}</b>`;
        feed.innerHTML = stopLine + `<div class="card">
          <h4>${esc(t("No Leads yet — that's expected on a young corpus"))}</h4>
          <p class="sum">${tf("Leads are computed from YOUR collected material; an empty feed means the signals haven't accumulated, never that the engine is gone. As the corpus grows you'll see: {rising} (terms accelerating vs their own baseline), {overtold}, {framing}, {promises} (a mentioned future date arrives), {editwar} on tracked Wikipedia pages, {quiet}, and {candidates} from offline discovery.", {
            rising: b(t("Rising now")),
            overtold: b(t("Overtold/Undertold")),
            framing: b(t("framing splits")),
            promises: b(t("promises due")),
            editwar: b(t("edit-war bursts")),
            quiet: b(t("regions gone quiet")),
            candidates: b(t("source candidates")),
          })}</p>
          <p class="muted" style="margin-top:6px">${esc(t("Collection and Leads update automatically in the background while you're online — there's nothing to start by hand."))}</p></div>`;
        return;
      }
      // Family-type colors: see famHue -- keyed on the family's STABLE name, so a
      // family keeps its colour as the set of non-empty families changes. Applied as
      // the card left-accent (--fam) so the feed stays scannable in "All", and echoed
      // as a dot in the family subtab. "All cards" is the default lens (a single
      // prioritised feed); the families are a lens, never a wall (§5).
      // The server's OWN family label, remembered per stable bucket key so a card's
      // provenance can carry it (ruling 16) without app.js keeping a second copy of
      // BUCKET_LABELS that could drift from the Python one.
      data.buckets.forEach(b => { if (b && b.bucket) _famLabels[b.bucket] = b.label || ""; });
      const html = data.buckets.map((b, bi) => {
        b.cards.forEach(c => { _briefCards[c.id] = c; });
        const cards = b.cards.map(cardHtml).join("");
        return `<div class="brief-bucket" data-fam="${bi}" style="--fam:${famHue(b.bucket)}">`
          + `<h3>${esc(b.label)} <span class="ct">· ${b.cards.length}</span></h3>`
          + `<div class="cards">${cards}</div></div>`;
      }).join("");
      // OVERVIEW (2026-08-01 rulings 5-8): the DEFAULT lens is the top card of each
      // family, taken from the feed's OWN already-sorted order — one ordering
      // system, not a second selector. Each card carries the visible "why this
      // card" (order_explain), which restores the transparency surface the
      // Settings restructure removed when it deleted the Leads preview. "All
      // Leads" keeps the full feed; nothing is lost, the wall is just no longer
      // the first thing you meet.
      const ovHtml = _overviewHtml(data, t);
      const famTabs = `<button class="active" data-tab="__ov">${esc(t("Overview"))}</button>`
        + `<button data-tab="__all">${esc(t("All Leads"))}</button>`
        + data.buckets.map((b, bi) =>
            `<button data-tab="${bi}"><span class="fam-dot" style="background:${famHue(b.bucket)}"></span>${esc(b.label)}</button>`).join("")
        + _homePanelTabsHtml(t);
      feed.innerHTML = banner
        + `<nav class="tabs home-fam" id="home-fam-subtabs">${famTabs}</nav>`
        + ovHtml + html;
      ooSubtabs($("home-fam-subtabs"), selectHomeFamily, {initial: _homeTabKey});
      selectHomeFamily(_homeTabKey);
      _renderOverviewTrends();
    }
    // FAMILY IDENTITY COLOUR (ruling 14, field feedback 2026-08-07).
    //
    // Was `bi => hsl((bi * 53) % 360 ...)` -- keyed on the family's POSITION in the
    // rendered list. Position is not identity: a family with no cards this pass is
    // omitted, so every family after it shifts up and changes colour. The colour
    // therefore moved for reasons that had nothing to do with the family, which makes
    // it useless as the thing it is for -- recognising a family at a glance.
    //
    // Keyed on `bucket`, the STABLE machine key ("rising", "overtold", ...), never on:
    //   * the index -- the defect above;
    //   * `label` -- that is the TRANSLATED display string, so hashing it would give a
    //     French reader different colours from an English one for the same families.
    //
    // Curated table + hash fallback, exactly like agCatHue below: the eight shipped
    // families get hand-picked hues that are pairwise separable (>= 30 degrees apart --
    // a hash alone can place two families a few degrees from each other, and "these two
    // look the same" is the whole failure being fixed), while a family added later still
    // gets a deterministic colour with no code change. Colour is decorative and
    // reinforcing: the label is always present and remains the real identifier.
    //
    // This CHANGES today's Home colours, which is the point -- ruling 14 accepts a new
    // palette in exchange for one that stops moving.
    // bucket key -> the family label the SERVER sent (filled by renderBriefing).
    const _famLabels = {};
    const FAM_HUE = {
      rising: 145, watch: 55, overtold: 25, context: 175,
      investigate: 205, undertold: 265, trust: 300, debunk: 340,
    };
    function famHue(name) {
      const key = String(name == null ? "" : name);
      let h = FAM_HUE[key];
      if (h == null) {
        // Same 31-multiplier walk as agCatHue, so the two surfaces derive an unknown
        // key's hue the same way rather than each inventing an arithmetic.
        let n = 0;
        for (let i = 0; i < key.length; i++) n = (n * 31 + key.charCodeAt(i)) >>> 0;
        h = n % 360;
      }
      return `hsl(${h} 60% 55%)`;
    }
    // The Overview lens: TOP-1 card per family, in the feed's own disclosed order.
    function _overviewHtml(data, t) {
      const tops = data.buckets.map((b, bi) => {
        const c = (b.cards || [])[0];
        if (!c) return "";
        // The card renders exactly as it does in its family (same component, same
        // actions), plus the disclosed reason it leads its family.
        // The ranking line as keyed frames (N-8): an older stored card has only the English.
        const frs = (Array.isArray(c.order_explain_i18n) && c.order_explain_i18n.length) ? c.order_explain_i18n : null;
        const whyText = frs ? cardFrames(frs) : (c.order_explain || "");
        // ONE STATEMENT OF THE ORDER PER SCREEN (row 76, R682/R685): every card's line opened
        // with the same sentence naming the ranking order, and the family caveat under the
        // Overview states that order once already. The card shows only its own facts ("This
        // lead: ..."); the whole line, order sentence included, stays in its hover.
        const _ORDER = "Ranked by a disclosed order (independent sources → sample magnitude → recency), never a score.";
        const own = frs && frs.length > 1 && frs[0] && frs[0].t === _ORDER ? cardFrames(frs.slice(1))
          : (!frs && whyText.startsWith(_ORDER + " ") ? whyText.slice(_ORDER.length + 1) : whyText);
        const why = whyText
          ? `<div class="ov-why" title="${esc(whyText)}">${esc(own || whyText)}</div>` : "";
        return `<div class="ov-item" style="--fam:${famHue(b.bucket)}">`
          // h3, not h4 (axe heading-order, 2026-09-09). Two things were wrong and
          // one change fixes both: Home's only other visible heading is the h2
          // "Briefing", so an h4 here SKIPS a level; and the card inside this
          // family also renders an h4, so the family header was announced at the
          // SAME level as the card it contains. h2 -> h3 (family) -> h4 (card)
          // matches the actual containment.
          //
          // No visual change, and that is the point PRH-32 already recorded:
          // heading level and visual size are separate concerns. `.ov-fam` sets
          // font-size:13px with a real class selector, which outranks the
          // zero-specificity `:where(.panel, dialog) :where(h3)` default -- measured
          // before and after: family 13px, card title 15px, width 354px, unchanged.
          + `<h3 class="ov-fam"><span class="fam-dot" style="background:${famHue(b.bucket)}"></span>${esc(b.label)}`
          + ` <a href="#" class="ov-more" data-on-click='selectHomeFamily(${esc(JSON.stringify(String(bi)))});return false'>`
          + `${esc(_tfn("all {n}", { n: String((b.cards || []).length) }))} →</a></h3>`
          + `<div class="cards">${cardHtml(c)}</div>${why}</div>`;
      }).join("");
      return `<div class="brief-bucket" data-fam="__ov">`
        + `<div id="ov-trending"></div>`
        + `<div class="ov-grid">${tops}</div>`
        + `<div class="card-caveat">${esc(t("One Lead per family, chosen by the same disclosed order as the full feed — independent sources, then sample magnitude, then recency. Never a score, and nothing is hidden: “All Leads” has every card."))}</div>`
        + `</div>`;
    }

    // -- S4.3: the synthesized-Leads carousel (Home dashboard) --------------------------- //
    // A rolling rotation of the TOP local-analytic Leads (never LLM — Home is zero-network).
    // PAUSABLE (WCAG 2.2: pause on hover/focus + a manual toggle); the caveat rides EVERY face
    // so a timed rotation never hides it (#23); each face DEEP-LINKS (#8) via the SAME action
    // the full card uses; ordering is the briefing's own (evidence tier + recency + spread —
    // never a hidden score). Hidden with <2 Leads so Home is never blank-and-silent.
    let _carTimer = null, _carIdx = 0, _carCards = [], _carPaused = false;

    function renderLeadsCarousel(cards) {
      const panel = $("home-carousel-panel"), host = $("home-carousel");
      if (!panel || !host) return;
      _carStop();
      _carCards = (cards || []).filter(c => c && c.title).slice(0, 8);
      if (_carCards.length < 2) { panel.hidden = true; host.innerHTML = ""; return; }
      panel.hidden = false;
      _carIdx = 0;
      // The words (the region's names and every button's label) are written by _carLabels, which a language switch
      // runs again (repaintLeadsCarousel, row 367); `data-i18n-dyn` keeps the walker off what it writes.
      host.innerHTML =
        `<div class="carousel" role="region" tabindex="0" data-i18n-dyn>`
        + `<div class="carousel-face" id="carousel-face" aria-live="polite"></div>`
        + `<div class="carousel-ctl">`
        +   `<button class="tiny secondary carousel-prev" data-on-click="carouselStep(-1)">‹</button>`
        +   `<button class="tiny secondary" id="carousel-pause" data-on-click="carouselToggle()" aria-pressed="false">⏸</button>`
        +   `<button class="tiny secondary carousel-next" data-on-click="carouselStep(1)">›</button>`
        +   `<span class="carousel-dots" id="carousel-dots"></span>`
        + `</div></div>`;
      const car = host.querySelector(".carousel");
      _carLabels();
      // WCAG 2.2: the auto-rotation pauses on hover/focus, plus the explicit pause toggle.
      car.addEventListener("mouseenter", _carHold);
      car.addEventListener("mouseleave", _carRelease);
      car.addEventListener("focusin", _carHold);
      car.addEventListener("focusout", _carRelease);
      car.addEventListener("keydown", (e) => {
        if (e.key === "ArrowLeft") { carouselStep(-1); e.preventDefault(); }
        else if (e.key === "ArrowRight") { carouselStep(1); e.preventDefault(); }
      });
      _carPaint();
      if (!_carPaused) _carStart();
    }

    // A card that counts something other than articles opens THAT, in every renderer (the flip card and the Leads
    // carousel alike): the source-candidates card counts CANDIDATES, and a text search of its key loaded 0 articles
    // behind a card saying 300 (field test 2026-11-14, row 64). "" when the card is an article set.
    function cardOpensElsewhere(c, cls) {
      if (!c || c.type !== "recipe_source_candidates") return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return `<button class="${esc(cls)}" data-on-click="showTab('sources')" title="${esc(t("Opens Settings → Advanced → Sources, where each candidate shows its evidence. Nothing is fetched or enabled until you decide."))}">${esc(t("Review the candidates"))}</button>`;
    }

    function _carPaint() {
      const face = $("carousel-face"); if (!face || !_carCards.length) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const c = _carCards[_carIdx]; if (!c) return;
      const n = _carCards.length;
      const aq = cardAnalyzeQuery(c);
      const aIds = (Array.isArray(c.article_ids) && c.article_ids.length) ? c.article_ids : null;
      const action = aIds
        ? `openCardCorpus(${esc(JSON.stringify(aIds))}, ${esc(JSON.stringify(aq))}, null, ${esc(JSON.stringify(cardProvenance(c)))})`
        : `openCardCorpusQuery(${esc(JSON.stringify(aq))}, null, ${esc(JSON.stringify(cardProvenance(c)))})`;
      // the CAVEAT rides EVERY rotated face — a timed rotation never hides it (#23 + the brief).
      const caveat = c.caveat ? `<p class="card-caveat">${esc(cardText(c, "caveat"))}</p>` : "";
      face.innerHTML =
        `<div class="carousel-card bk-${esc(c.bucket)}" role="group" aria-label="${esc(t("Lead"))} ${_carIdx + 1} / ${n}">`
        + `<h4${cardTitleTip(c)}>${esc(cardTitle(c))}</h4>`
        + (c.summary ? `<p class="sum">${esc(cardText(c, "summary"))}</p>` : "")
        + caveat
        + `<div>${cardOpensElsewhere(c, "tiny") || `<button class="tiny" data-on-click="${action}">${esc(t("Open corpus"))} ↗</button>`}</div>`
        + `</div>`;
      const dots = $("carousel-dots");
      if (dots) dots.innerHTML = _carCards.map((_, i) =>
        `<button class="carousel-dot${i === _carIdx ? " on" : ""}" data-on-click="carouselGo(${i})" aria-label="${esc(t("Lead"))} ${i + 1}"${i === _carIdx ? ' aria-current="true"' : ""}></button>`).join("");
    }

    function carouselStep(d) {
      if (!_carCards.length) return;
      _carIdx = (_carIdx + d + _carCards.length) % _carCards.length;
      _carPaint();
    }
    function carouselGo(i) { _carIdx = i; _carPaint(); }
    function carouselToggle() {
      _carPaused = !_carPaused;
      _carLabels();
      if (_carPaused) _carStop(); else _carStart();
    }
    // The carousel's own words, from the state it holds (the pause button follows _carPaused).
    function _carLabels() {
      const host = $("home-carousel"), car = host && host.querySelector(".carousel");
      if (!car) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      car.setAttribute("aria-roledescription", t("carousel"));
      car.setAttribute("aria-label", t("Leads"));
      const prev = host.querySelector(".carousel-prev"), next = host.querySelector(".carousel-next");
      if (prev) prev.setAttribute("aria-label", t("Previous Lead"));
      if (next) next.setAttribute("aria-label", t("Next Lead"));
      const b = $("carousel-pause");
      if (b) b.hidden = _carReducedMotion();  // reduced motion: it never turns by itself, so there is nothing to pause
      if (b) {
        b.textContent = _carPaused ? "▶" : "⏸";
        b.setAttribute("aria-pressed", _carPaused ? "true" : "false");
        b.setAttribute("aria-label", _carPaused ? t("Play the carousel") : t("Pause the carousel"));
      }
    }
    // THE REPAINT (row 367), from app-boot.js's ONE oo:langchange listener: the words and the face showing, from
    // the cards and the position held -- the rotation keeps its place and its timer; nothing for a carousel not drawn.
    function repaintLeadsCarousel() {
      const host = $("home-carousel");
      if (!host || !_carCards.length || !host.querySelector(".carousel")) return;
      _carLabels();
      _carPaint();
    }
    // Row 1071 (the APG carousel pattern): while it rotates by itself the face is not a live region, so a screen reader
    // is not interrupted every 7 s; stopped (paused, hovered, focused), a slide the person moved to is announced. A
    // person who asked for reduced motion gets no automatic rotation at all.
    function _carFaceLive(live) { const f = $("carousel-face"); if (f) f.setAttribute("aria-live", live ? "polite" : "off"); }
    function _carReducedMotion() {
      try { return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) { return false; }
    }
    function _carStart() {
      _carStop();
      if (_carPaused || _carCards.length < 2 || _carReducedMotion()) return;
      _carFaceLive(false);
      _carTimer = setInterval(() => carouselStep(1), 7000);
    }
    function _carStop() { if (_carTimer) { clearInterval(_carTimer); _carTimer = null; } _carFaceLive(true); }
    function _carHold() { _carStop(); }                 // hover/focus pause (keeps the user's toggle state)
    // The pointer leaving does not restart a carousel that keyboard focus is still inside (row 1071's read).
    function _carRelease() {
      const car = $("home-carousel") && $("home-carousel").querySelector(".carousel");
      if (car && car.contains(document.activeElement)) return;
      if (!_carPaused) _carStart();
    }

    // The "pleasing progress bar" for a background briefing recompute (remarks 6/7).
    // Determinate once producers report (done/total), indeterminate until then. Honest:
    // it counts ANALYSES completed, not elapsed time (producers vary in cost), and is
    // labelled as such — never a fabricated time estimate.
    function briefProgressHtml(data, t) {
      t = t || ((s) => s);
      const p = data.progress || {};
      const total = +p.total || 0, done = +p.done || 0;
      const label = data.building ? t("Building your briefing…") : t("Updating your briefing…");
      const bar = total > 0
        ? `<progress max="${total}" value="${done}" style="width:100%;height:8px"></progress>`
        : `<progress style="width:100%;height:8px"></progress>`;
      const detail = total > 0 ? `${done} / ${total} ${t("analyses")}` : "";
      return `<div class="brief-progress card" role="status" aria-live="polite" style="margin-bottom:10px">`
        + `<div style="display:flex;justify-content:space-between;gap:8px">`
        + `<span>${esc(label)}</span><span class="muted">${esc(detail)}</span></div>${bar}</div>`;
    }
    // Re-poll the briefing while a background recompute runs so the bar advances and the
    // final cards appear without a manual reload. One timer at a time; renderBriefing
    // cancels it on a non-refreshing payload. 1.5 s is responsive without hammering.
    let _briefRepoll = null;
    function _scheduleBriefRepoll() {
      if (_briefRepoll) return;
      _briefRepoll = setTimeout(() => {
        _briefRepoll = null;
        // Row 792: a hidden tab asks nothing. The 15 s live poll already stood still while hidden;
        // this 1.5 s chain did not, for as long as a refresh ran. It waits here and asks again once shown.
        if (document.hidden) { _scheduleBriefRepoll(); return; }
        loadBriefing();
      }, 1500);
    }
    function _cancelBriefRepoll() {
      if (_briefRepoll) { clearTimeout(_briefRepoll); _briefRepoll = null; }
    }
    // The standalone Home panels become SUBTABS beside the families (ruling 7a):
    // the long scroll was every block stacked at once. They keep their own DOM,
    // their own loaders and their own honest empty states — only their visibility
    // is driven from here, so nothing is lost and no listener is re-bound.
    let _homeTabKey = "__ov";
    const _HOME_PANEL_TABS = [
      {key: "__recent", id: "home-recent-panel", label: "Most recent"},
      {key: "__latest", id: "home-latest-panel", label: "Latest in your corpus"},
      {key: "__channels", id: "home-channels-panel", label: "By channel"},
    ];
    // A panel tab appears only once its panel has something to show: these panels
    // unhide themselves when loaded (and stay hidden when there is nothing), so
    // offering a tab onto an empty panel would be offering an empty room.
    function _homePanelTabsHtml(t) {
      return _HOME_PANEL_TABS.filter(p => { const el = $(p.id); return el && !el.hidden; })
        .map(p => `<button data-tab="${p.key}">${esc(t(p.label))}</button>`).join("");
    }
    function selectHomeFamily(key) {
      _homeTabKey = key;
      const panelKeys = _HOME_PANEL_TABS.map(p => p.key);
      const onPanel = panelKeys.indexOf(key) !== -1;
      document.querySelectorAll("#briefing-feed .brief-bucket").forEach(el => {
        const fam = el.dataset.fam;
        const show = onPanel ? false
          : (key === "__ov") ? (fam === "__ov")
          : (key === "__all") ? (fam !== "__ov")
          : (fam === key);
        el.style.display = show ? "" : "none";
      });
      // Clearing the inline style (rather than forcing a display) lets each panel's
      // own `hidden` still win — a panel with nothing to show stays hidden even
      // while its tab is selected, instead of rendering an empty box.
      _HOME_PANEL_TABS.forEach(p => {
        const el = $(p.id);
        if (el) el.style.display = (key === p.key) ? "" : "none";
      });
      // Trending is folded INTO Overview as a compact row, so its standalone panel
      // no longer competes for the same screen (ruling 7a).
      const tr = $("home-trends-panel");
      if (tr) tr.style.display = "none";
    }
    // Re-sync after an async panel loader unhides its panel: the subtab list is
    // built from what is actually available, so a panel that arrives late must be
    // able to claim its tab (and must not stay force-hidden by a stale inline
    // style set before it had content).
    function _syncHomeSubtabs() {
      const nav = $("home-fam-subtabs");
      if (!nav) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const want = _HOME_PANEL_TABS.filter(p => { const el = $(p.id); return el && !el.hidden; })
        .map(p => p.key).join(",");
      const have = Array.prototype.slice.call(nav.querySelectorAll("button[data-tab]"))
        .map(b => b.dataset.tab).filter(k => _HOME_PANEL_TABS.some(p => p.key === k)).join(",");
      if (want === have) { selectHomeFamily(_homeTabKey); return; }
      _HOME_PANEL_TABS.forEach(p => {
        const btn = nav.querySelector(`button[data-tab="${p.key}"]`);
        const el = $(p.id), avail = !!(el && !el.hidden);
        if (avail && !btn) {
          const b = document.createElement("button");
          b.dataset.tab = p.key; ooLive(b, () => t(p.label));   // held: follows a language switch (row 367)
          nav.appendChild(b);
        } else if (!avail && btn) {
          if (_homeTabKey === p.key) _homeTabKey = "__ov";
          btn.remove();
        }
      });
      ooSubtabs(nav, selectHomeFamily, {initial: _homeTabKey});
      selectHomeFamily(_homeTabKey);
    }
    // The compact Trending row inside Overview (ruling 7a). Reuses the SAME stashed
    // payload the standalone panel already fetched — no second request, no new poll.
    function _renderOverviewTrends() {
      const host = $("ov-trending");
      if (!host) return;
      // A stash fetched for ANOTHER UI language would paint its translated words under
      // this language's tags (M8's defect, here). Leave the row as it is: the
      // `loadHomeTrends` a language switch runs is re-fetching, and paints it when done.
      if (_homeTrendLang && _homeTrendLang !== uiLangCode()) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const terms = _homeTrendTerms || [];
      if (!terms.length) { host.innerHTML = ""; return; }
      // The label through the ONE helper (M7): a foreign word carries its tier tag here
      // as on every other keyword surface; the QID goes after the chip, since a nested
      // anchor would close this one early.
      const chips = terms.slice(0, 6).map(x =>
        `<a class="chip tiny" href="#" data-on-click='openAnalysisFor(${esc(JSON.stringify(x.term))});return false'`
        + ` title="${esc(t("Open this keyword's own analysis window"))}">${kwLabelHtml(x, {inLink: true})}`
        + ` <span class="muted">${esc(growthFallback(x) || trendRateText(x, {short: true}))}</span></a>${kwQidHtml(x)}`).join("");
      // The label takes the locale's own separator ("Tendances :", "热门："), not a welded
      // English colon (click-through B16, V13); the chips are the value that follows it.
      host.innerHTML = `<div class="ov-trend"><span class="muted">${ooLabelHtml(esc(t("Trending now")), "").trimEnd()}</span>${chips}`
        + `<a class="ov-more" href="#" data-on-click="showTab('insights');return false">${esc(t("More in Insights"))} →</a></div>`
        + (_homeTrendCaveat ? `<div class="hint muted" style="font-size:11px">${esc(_homeTrendCaveat)}</div>` : "");
    }

    // The query that reproduces a card's article selection in the analysis window
    // (maintainer 2026-06-16: clicking a card opens the unified analysis interface
    // "whose corpus corresponds to the selection of articles the card identified").
    // Prefer the quoted term in the title (the original searchable surface form),
    // then the card key (the normalized term/identity), then the bare title. For
    // keyword/topic cards this is the EXACT, full selection (openAnalysisFor re-runs
    // the same FTS search); for set-based cards it is the closest honest query and
    // the analysis window states its scope.
    // The entity a Lead names, from its title's DATA (row 178): "" when it names none.
    function cardEntityName(c) {
      if (!c || c.type === "watch_match") return "";
      const pools = [c.title_vars || {}];
      ((c.i18n && Array.isArray(c.i18n.title)) ? c.i18n.title : []).forEach((fr) => pools.push((fr && fr.v) || {}));
      for (const k of ["term", "keyword", "name", "country"]) {
        for (const v of pools) {
          if (typeof v[k] === "string" && v[k].trim()) return v[k].trim();
        }
      }
      return "";
    }
    function cardAnalyzeQuery(c) {
      const m = (c.title || "").match(/[“"]([^”"]{2,})[”"]/);
      if (m && m[1].trim()) return m[1].trim();
      if (c.key && String(c.key).trim()) return String(c.key).trim();
      return (c.title || "").replace(/[“”"]/g, "").trim();
    }
    // S4.5: a card's DISPLAY title. When the producer emits a translatable title
    // (title_i18n = a fixed keyable template + title_vars = language-neutral data),
    // render OOI18N.tf(template, vars) — the frame translates ×12, the keyword term
    // stays data. Otherwise the English `title` (additive fallback; cards without a
    // template, or a browser without tf, are byte-identical to before).
    function cardTitle(c) {
      if (c && c.title_i18n && window.OOI18N && OOI18N.tf) return OOI18N.tf(c.title_i18n, _cardFrameVars({v: c.title_vars}));
      if (c && c.i18n && Array.isArray(c.i18n.title) && c.i18n.title.length && window.OOI18N && OOI18N.tf) return cardFrames(c.i18n.title);
      return (c && c.title) || "";
    }
    // THE REST OF A LEAD IN THE UI LANGUAGE (re-walk L-1/L-2/N-8, 2026-09-27). Only five
    // producers' titles had a keyed frame; every summary, method, caveat and ranking line
    // was English prose with its data welded in, so no key could match it. A card now
    // carries keyed FRAMES (`c.i18n[field]` = [{t, v, tr, md}], src/briefing/card.py):
    // each template translates ×12 and its data stays data -- a number through fmtNum,
    // a `tr` var through t() (a tone word, a tier), an `md` var as this language's month
    // and day. A card stored before frames existed has none, and its field goes through
    // t(): a constant caveat or method keyed verbatim translates, a sentence carrying data
    // stays in its English. Never a half-filled frame.
    function _cardMonthDay(md) {
      const m = /^(\d{1,2})-(\d{1,2})$/.exec(String(md));
      if (!m) return String(md);
      try {
        return new Intl.DateTimeFormat(document.documentElement.lang || "en",
          {month: "long", day: "numeric", timeZone: "UTC"}).format(new Date(Date.UTC(2000, +m[1] - 1, +m[2])));
      } catch (_e) { return String(md); }
    }
    function _cardFrameVars(fr) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tr = (fr && fr.tr) || [], md = (fr && fr.md) || [], v = (fr && fr.v) || {}, out = {};
      const rtl = document.documentElement.dir === "rtl";
      Object.keys(v).forEach(k => {
        if (v[k] == null) return;
        if (tr.indexOf(k) !== -1) out[k] = t(String(v[k]));
        else if (md.indexOf(k) !== -1) out[k] = _cardMonthDay(v[k]);
        else if (typeof v[k] === "number" && typeof fmtNum === "function") out[k] = fmtNum(v[k]);
        // DATA that is not a number (an ISO date, a keyword, a title) rides in a FIRST STRONG ISOLATE in a
        // right-to-left line (item 22). After an Arabic letter a punctuation-joined run such as 2025-12-14 is
        // laid out as 14-12-2025 -- a misread date, not an ugly one -- because the hyphen is no longer
        // joined to the digits; the isolate keeps the value one run in its own direction. Plain characters
        // (they survive esc() and a title), and only where the line is right-to-left: a left-to-right
        // reader's text stays byte-identical.
        else out[k] = rtl ? "\u2068" + String(v[k]) + "\u2069" : String(v[k]);
      });
      return out;
    }
    function cardFrames(frames) {
      // Without the i18n engine, fill the English template (never show a bare "{n}").
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, vars) => String(s).replace(/\{(\w+)\}/g, (m, k) => (vars[k] == null ? m : String(vars[k]))));
      // Sentences join with a space, except after a full-width stop (zh/ja "。"), where
      // that script puts none.
      return (frames || []).filter(fr => fr && fr.t)
        .map(fr => tf(fr.t, _cardFrameVars(fr))).filter(Boolean)
        .reduce((out, s) => (!out ? s : out + (/[　-〿＀-￯]$/.test(out) ? "" : " ") + s), "");
    }
    function cardText(c, field) {
      const fr = c && c.i18n && c.i18n[field];
      if (Array.isArray(fr) && fr.length && window.OOI18N && OOI18N.tf) return cardFrames(fr);
      const s = (c && c[field]) || "";
      return (s && window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s;
    }
    // The type chip: a keyed label per card type, never the raw id with its underscores
    // swapped (it read "SOURCE LAUNDERING" in every language). A type added later and not
    // yet listed still shows its id, as before.
    const _CARD_TYPE_LABELS = {
      rising: "Rising", rising_held: "Rising", framing_split: "Framing split", record_reshaped: "Record reshaped",
      price_narrative: "Price vs coverage", stale_data: "Stale data", diet_self_audit: "Reading diet",
      echo_chamber: "Echo chamber", lonely_signal: "Lonely signal",
      capacity_implausible: "Implausible capacity", emotion_profile: "Emotion profile",
      ip_litigation_pulse: "Litigation pulse", ownership_change: "Ownership change",
      law_change: "Law change", model_legislation: "Model legislation", story_lineage: "Story lineage",
      coverage_advisor: "Coverage advisor", weather_corroboration: "Weather check",
      space_time_convergence: "Space-time convergence", watch_match: "Watch matched",
      source_laundering: "Source laundering", recycled_claim: "Recycled claim",
      headline_body_mismatch: "Headline vs body", manufactured_emergence: "Sudden emergence",
      flooded_topic: "Flooded topic", copypasta: "Copied wording", buried_topic: "Buried topic",
      severity_alert: "Alert", disputed_chronology: "Disputed chronology",
      story_propagation: "Story propagation", supply_chain_ripple: "Supply-chain ripple",
      supergroup_rising: "Theme rising", on_the_horizon: "On the horizon", through_time: "Through time",
      recipe_promise: "Promise due", recipe_edit_war: "Edit burst", recipe_quiet_region: "Quiet region",
      recipe_source_candidates: "Source candidates", osm_tag_completeness: "Map data completeness",
    };
    function cardTypeLabel(type) {
      const label = _CARD_TYPE_LABELS[type];
      if (!label) return String(type || "").replace(/_/g, " ");
      return (window.OOI18N && OOI18N.t) ? OOI18N.t(label) : label;
    }
    // A law-change title carries its jurisdiction as a CODE ("Law changed (FRA): …");
    // Q302 puts the localised name in the hover, so the heading gets that title. Only
    // a card whose signal names ONE jurisdiction qualifies (L6).
    function cardTitleTip(c) {
      const j = c && c.signal && c.signal.jurisdiction;
      if (!j || j === "—") return "";
      const tip = ooCountryTitle(j);
      return tip ? ` title="${esc(tip)}"` : "";
    }
    // Click a Lead card to FLIP it (front <-> back). Inner controls (buttons/links/
    // inputs) are not flip triggers. Keyboard: Enter/Space flips when focused.
    // The bindings pass the clicked control; the card is its nearest .card.
    function leadFlipFrom(el, ev) { return leadFlip(el.closest(".card"), ev); }
    function leadFlipKeyFrom(el, ev) { return leadFlipKey(el.closest(".card"), ev); }
    function leadFlip(card, ev) {
      if (ev && ev.target && ev.target.closest("button,a,input,label,details,summary")) return;
      card.classList.toggle("flipped");
    }
    function leadFlipKey(card, ev) {
      if ((ev.key === "Enter" || ev.key === " ") &&
          !(ev.target && ev.target.closest("button,a,input,label,details,summary"))) {
        ev.preventDefault();
        card.classList.toggle("flipped");
      }
    }
    // dblclick-opens-duplicate-analysis-tabs (P1): a fast double-click (or an
    // accidental double-tap) on a card's "Open corpus" button fired window.open()
    // twice at the identical URL before the first tab settled -- neither
    // openCardCorpus nor openAnalysisInNewTab guarded against a second call for the
    // same URL in quick succession. A single user action should be idempotent
    // against an accidental repeat activation, so both now route through one
    // shared debounce: a call for the SAME URL within 700ms of the last one is a
    // no-op (a deliberate second open of a DIFFERENT corpus a moment later still
    // works normally -- only the identical-URL-in-quick-succession case is guarded).
    let _lastCorpusOpenUrl = "", _lastCorpusOpenAt = 0;
    function _openCorpusUrlOnce(url) {
      const now = Date.now();
      if (url === _lastCorpusOpenUrl && (now - _lastCorpusOpenAt) < 700) return;
      _lastCorpusOpenUrl = url; _lastCorpusOpenAt = now;
      window.open(url, "_blank", "noopener");
    }
    // Open the card's corpus IN A NEW WINDOW (maintainer 2026-06-23) — a real browser
    // tab the SPA hydrates from the URL (boot handler below), so the analysis lives
    // outside the current view. Exact set when the card carries article_ids, else the
    // seed query (the diagnostic flags any card whose query loses its corpus).
    // ---- LEAD PROVENANCE TRANSPORT (rulings 15/16) ---------------------------- //
    //
    // Ruling 16: the WHOLE provenance travels with a card into its analysis window --
    // the card, its family, the producer, the trigger, the method and the caveat.
    // TRANSPORT, never a new measurement: every field below is read off the card the
    // reader actually clicked and carried verbatim.
    //
    // Carried through localStorage under a one-shot token, not in the URL, because the
    // analysis opens in a NEW BROWSER TAB: sessionStorage does not cross tabs, and the
    // method + caveat + trigger math are whole sentences and rows, which would make an
    // unwieldy URL and can exceed length limits. The token is single-use -- the reading
    // tab deletes the entry as soon as it has it -- and a sweep bounds what a tab that
    // never opened can leave behind, so this can never grow without limit.
    const _AN_PROV_PREFIX = "oo.an.prov.";
    const _AN_PROV_KEEP = 8;        // most recent handoffs retained by the sweep
    const _AN_PROV_MAX_AGE_MS = 36e5;   // and nothing older than an hour survives it
    // The six fields ruling 16 names, read off the card. `bucket` is the STABLE family
    // key (the label is translated at render time, and the hue is derived from the key),
    // and `type` IS the producer identity -- one producer emits one card type.
    function cardProvenance(c) {
      if (!c) return null;
      return {
        card: cardTitle(c) || c.title || "",
        bucket: c.bucket || "",
        // The family's display label, taken from the server's own briefing payload at
        // the moment the card is rendered. Carried rather than looked up on arrival:
        // the analysis opens in a NEW browser tab, which may never have loaded Home and
        // so would have no label table at all.
        family: (c.bucket && _famLabels[c.bucket]) || "",
        producer: c.type || "",
        trigger: c.trigger || null,
        // In the reader's language at the moment of the click, like `card` above: the
        // analysis window's own t() leaves an already-translated sentence as it is.
        method: cardText(c, "method"),
        caveat: cardText(c, "caveat"),
      };
    }
    function _anProvSweep() {
      try {
        const now = Date.now();
        const mine = [];
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i);
          if (k && k.indexOf(_AN_PROV_PREFIX) === 0) mine.push(k);
        }
        // Newest first: the token's tail is the creation time in base 36.
        mine.sort().reverse();
        mine.forEach((k, idx) => {
          const born = parseInt(String(k.slice(_AN_PROV_PREFIX.length)).split("-")[0], 36);
          const stale = !Number.isFinite(born) || (now - born) > _AN_PROV_MAX_AGE_MS;
          if (idx >= _AN_PROV_KEEP || stale) localStorage.removeItem(k);
        });
      } catch (_e) { /* private mode / quota -- a colour-and-caption feature never blocks a click */ }
    }
    function _anProvStash(prov) {
      if (!prov) return "";
      try {
        const token = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);
        localStorage.setItem(_AN_PROV_PREFIX + token, JSON.stringify(prov));
        _anProvSweep();
        return token;
      } catch (_e) { return ""; }   // no storage -> the window still opens, just without the header
    }
    function _anProvTake(token) {
      if (!token) return null;
      try {
        const raw = localStorage.getItem(_AN_PROV_PREFIX + token);
        localStorage.removeItem(_AN_PROV_PREFIX + token);   // single use
        return raw ? JSON.parse(raw) : null;
      } catch (_e) { return null; }
    }
    function openCardCorpus(ids, label, tab, prov) {
      const p = new URLSearchParams();
      p.set("corpus", (ids || []).join(","));
      if (label) p.set("label", label);
      if (tab) p.set("tab", tab);   // item #5: land the new window on the type's best subtab
      const token = _anProvStash(prov);
      if (token) p.set("prov", token);
      _openCorpusUrlOnce("/?" + p.toString());
    }
    // Open a query's analysis window in a NEW BROWSER TAB (field remark 9: search +
    // Enter should open a new tab). A fresh SPA boot hydrates ?analyze= via
    // _hydrateCardCorpus() → openAnalysisFor(), so the new tab lands on the same
    // analysis. Shared by the home-card flip and the omnibar/palette Enter.
    function openAnalysisInNewTab(q, tab, prov) {
      const p = new URLSearchParams();
      p.set("analyze", q || "");
      if (tab) p.set("tab", tab);   // optional deep-link subtab (item #5); omnibar Enter omits it
      const token = _anProvStash(prov);
      if (token) p.set("prov", token);
      _openCorpusUrlOnce("/?" + p.toString());
    }
    function openCardCorpusQuery(q, tab, prov) { openAnalysisInNewTab(q, tab, prov); }
    // Route a Lead to the most useful analysis subtab for its type (item #5): a rising
    // keyword -> its Trend; a coordination/near-dup/framing Lead -> Related; a reading-diet
    // or coverage Lead -> Sources; a space-time convergence -> When/Where/Who. Anything
    // else lands on Overview. The deep-link only applies a tab whose an-<tab> panel exists.
    const _CARD_SUBTAB = {
      rising: "trend", manufactured_emergence: "trend", price_narrative: "trend",
      echo_chamber: "related", source_laundering: "related", flooded_topic: "related",
      copypasta: "related", recycled_claim: "related", headline_body_mismatch: "related",
      framing_split: "related",
      diet_self_audit: "sources", coverage_advisor: "sources", reading_diet: "sources",
      space_time_convergence: "www", weather_corroboration: "www",
    };
    function cardSubtab(c) { return (c && _CARD_SUBTAB[c.type]) || "overview"; }
    // A producer hands over the raw float it computed (0.4090909090909091), and the units
    // principle is one shared formatter, never raw float tails (the journalist walk,
    // 2026-09-30). Whole numbers and words stay as they are; a fraction of one keeps three
    // significant digits (so a small share is not rounded to a false zero), and anything
    // larger goes through fmtNum, the shared formatter.
    function _sigValueText(v) {
      if (typeof v !== "number" || !isFinite(v) || Number.isInteger(v)) return v;
      if (Math.abs(v) >= 1) return fmtNum(v);
      const s = Number(v.toPrecision(3));
      return Math.abs(s) >= 1e-4 ? String(s) : v.toExponential(2);
    }
    function cardHtml(c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sig = c.signal || {};
      const sigLine = (sig.metric != null && sig.value != null)
        ? `<div class="sig">${esc(sig.metric)} = ${esc(_sigValueText(sig.value))}${c.n != null ? " · n=" + c.n : ""}</div>` : "";
      const evid = (c.evidence || []).filter(e => e && (e.url || e.title)).slice(0, 3).map(e => {
        const label = esc(e.title || e.url);
        const meta = [e.source, ooIsoDate(e.published_at)].filter(Boolean).map(esc).join(" · ");
        // External evidence opens the LOCAL preview first (invariant #6
        // extension, maintainer-repeated first target): never a bare jump.
        const ext = e.url && /^https?:\/\//i.test(e.url);
        const link = e.article_id
          ? `<a href="/api/articles/${e.article_id}/view" target="_blank" rel="noopener" title="offline stored copy">${label}</a>`
          : (e.url
            ? (ext
              ? `<a href="${esc(safeUrl(e.url))}" data-on-click="ooPrevent(event);openLinkPreview(${esc(JSON.stringify(safeUrl(e.url)))})" title="Opens the local preview first — what your database knows about this link">${label}</a>`
              : `<a href="${esc(safeUrl(e.url))}" target="_blank" rel="noopener noreferrer">${label}</a>`)
            : label);
        return `<span>${link}${meta ? ` <span class="muted">— ${meta}</span>` : ""}</span>`;
      }).join("");
      const evidBlock = evid ? `<div class="evid">${evid}</div>` : "";
      const dismiss = c.dismissible === false ? ""
        : `<button class="ghost tiny" data-on-click="dismissCard(${esc(JSON.stringify(c.id))}, ${esc(JSON.stringify(c.type || ''))})">Dismiss</button>`;
      // Echo-chamber cards carry an actor signature: offer user-guided collapse (never auto).
      let collapseBtn = "";
      if (c.type === "echo_chamber" && sig.signature) {
        collapseBtn = sig.collapse_applied
          ? `<button class="secondary tiny" data-on-click="cardCollapse(${esc(JSON.stringify(sig.signature))}, false)">Expand (revert)</button>`
          : `<button class="secondary tiny" data-on-click="cardCollapse(${esc(JSON.stringify(sig.signature))}, true)" title="Count this coordinated network as one voice (reversible, stays flagged)">Collapse to one actor</button>`;
      }
      // Weather-corroboration cards (if-this-then-SUGGEST, 2026-06-12): the
      // bounded Open-Meteo fetch happens ONLY from this button, behind the one
      // consent popup — the producer that made the card never touched the network.
      let weatherBtn = "";
      let weatherBox = "";
      if (c.type === "weather_corroboration" && sig.lat != null && sig.lon != null) {
        weatherBtn = `<button class="secondary tiny" data-on-click="cardWeatherFetch(${esc(JSON.stringify(c.id))})" title="Fetches the bounded Open-Meteo slice for this place and window — only after your consent.">Fetch weather context</button>`;
        weatherBox = `<div class="wx" id="wx-${c.id}" style="margin-top:6px"></div>`;
      }
      // Investigation recipe (0.0.8 WP8/RM-20): opens /investigate in a NEW tab,
      // fully URL-parameterised (shareable, no hidden state), main UI stays put.
      let recipeBtn = "";
      if (c.recipe && c.recipe.view) {
        const qp = new URLSearchParams({view: c.recipe.view, ...(c.recipe.params || {})});
        recipeBtn = `<a class="btnlike tiny" href="/investigate?${qp.toString()}" target="_blank" rel="noopener" title="Opens a dedicated investigation view in a new tab">Open investigation ↗</a>`;
      }
      // Flip cards (maintainer 2026-06-23): the front is the lead at a glance; the
      // BACK carries the method + the exact math + the caveat + evidence + the action
      // row. The verbose "why"/math is no longer behind a per-card "?" — the flip IS
      // the detail layer (the back has room). The plain sentence is ONE constant per
      // card type and each math label a constant, so both go through t() here, exactly
      // as the analysis window's provenance block does (re-walk L-2: the "Why am I
      // seeing this?" sentence stayed English under a translated method); math values
      // are numbers/symbols (language-neutral).
      const _whyRows = (c.trigger && c.trigger.math || []).map(r =>
        // Row 1248: a row may carry a constant hint, the label's hover (what the figure counts and what it leaves out).
        `<tr><td${r.hint ? ` title="${esc(t(r.hint))}"` : ""}>${esc(t(r.label))}</td><td class="why-val">${esc(r.value)}</td></tr>`).join("");
      const _whyPlain = (c.trigger && c.trigger.plain) ? `<p class="why-plain">${esc(t(c.trigger.plain))}</p>` : "";
      const methodBlock = c.method ? `<div class="mc">${ooLabelHtml(`<b>${esc(t("Method"))}</b>`, esc(cardText(c, "method")))}</div>` : "";
      const mathBlock = _whyRows
        ? `<details class="card-info"><summary>${esc(t("The exact math"))}</summary>
             <table class="why-math">${_whyRows}</table></details>` : "";
      // The CAVEAT is VISIBLE on the BACK — an equal side of the card, revealed by ONE
      // flip (never a hidden toggle), right beside the action that opens its corpus
      // (#23 amended 2026-06-23 / informed-consent preserved by LAYERING, not hiding).
      const caveatLine = c.caveat ? `<p class="card-caveat">${esc(cardText(c, "caveat"))}</p>` : "";
      // The standardized, family-themed "open corpus" button — opens the card's corpus
      // IN A NEW WINDOW (exact set when the card carries article_ids, else the seed query).
      const _aq = cardAnalyzeQuery(c);
      const _aIds = (Array.isArray(c.article_ids) && c.article_ids.length) ? c.article_ids : null;
      const _tab = cardSubtab(c);   // item #5: the most useful analysis subtab for this Lead's type
      // Ruling 16: the whole provenance travels with the card into its analysis window.
      const _prov = cardProvenance(c);
      const _openCorpus = _aIds
        ? `openCardCorpus(${esc(JSON.stringify(_aIds))}, ${esc(JSON.stringify(_aq))}, ${esc(JSON.stringify(_tab))}, ${esc(JSON.stringify(_prov))})`
        : `openCardCorpusQuery(${esc(JSON.stringify(_aq))}, ${esc(JSON.stringify(_tab))}, ${esc(JSON.stringify(_prov))})`;
      // A card about SOURCE CANDIDATES counts candidates, not articles: a text search of its key loaded 0 articles
      // behind a card saying 300 (field test 2026-11-14, row 64). It opens the candidates themselves instead.
      const _view = cardOpensElsewhere(c, "lead-open");
      const openBtn = _view
        ? _view
        : (_aq
          ? `<button class="lead-open" data-on-click="${_openCorpus}" title="${esc(t("Open this Lead's corpus in a new window"))}">${esc(t("Open corpus"))} ↗</button>`
          : "");
      // Row 178: the NAME a Lead is about, read from its title's data (a keyed frame's or title_vars'
      // term / keyword / name / country), never regexed from the English title, which also quotes headlines
      // and verbatim phrases that name no item. A watch's name is the operator's own label, not an entity.
      // Resolved to its Wikidata item only when pressed (row 178 review).
      const _dq = cardEntityName(c);
      const dossierBtn = (_dq && typeof _dossierTermOf === "function" && _dossierTermOf(_dq))
        ? `<button class="secondary tiny" data-on-click="openDossierForTerm(${esc(JSON.stringify(_dq))})" title="${esc(t("Open the dossier of the Wikidata item this Lead names, when exactly one is known"))}">${esc(t("Dossier"))}</button>`
        : "";
      const chip = `<span class="chip">${esc(cardTypeLabel(c.type))}</span>`;
      const _title = cardTitle(c);
      // lead-card-nested-interactive (P1, axe): role="button" tabindex="0" on this
      // OUTER container, while it ALSO hosted genuinely interactive descendants
      // (the back face's buttons/links once flipped), is an invalid ARIA pattern --
      // a "button" must not contain more focusable content. leadFlip/leadFlipKey
      // already guarded against clicks/keys originating from a nested interactive
      // element (so the CLICK BEHAVIOUR was already correct), but the STRUCTURE
      // itself was wrong. Fixed by moving the interactive button role onto the
      // FRONT face specifically (it has no interactive children of its own -- chip/
      // heading/summary/sig-line/hint are all plain text), and giving the BACK
      // face's own "Back" hint its own small, explicitly-scoped button instead of
      // relying on the whole (interactive-descendant-hosting) back face being
      // itself a button. The outer container is now role="group" -- a plain
      // semantic wrapper, not an interactive element that could conflict with what
      // it contains. The front carries NO aria-label: its name is its own visible text (type, title, summary,
      // signal, hint), so a speech user who says what they see reaches it (axe label-content-name-mismatch,
      // row 160); a title-only label dropped everything else the sighted reader is shown.
      return `<div class="card bk-${esc(c.bucket)}" data-card="${c.id}" role="group" aria-label="${esc(_title)}">
        <div class="card-inner">
          <div class="card-face card-front" tabindex="0" role="button"
               data-on-click="leadFlipFrom(this, event)" data-on-keydown="leadFlipKeyFrom(this, event)">
            ${chip}
            <h4${cardTitleTip(c)}>${esc(_title)}</h4>
            <p class="sum">${esc(cardText(c, "summary"))}</p>
            ${sigLine}
            <span class="lead-flip-hint">${esc(t("Details & corpus"))} ⟲</span>
          </div>
          <div class="card-face card-back">
            ${chip}
            ${caveatLine}
            ${methodBlock}
            ${(_whyPlain || mathBlock) ? `<div class="why-mathlabel">${esc(t("Why am I seeing this?"))}</div>` : ""}
            ${_whyPlain}
            ${mathBlock}
            ${evidBlock}
            ${weatherBox}
            <div class="acts">
              ${openBtn}
              ${typeof ooPatternListButton === "function" ? ooPatternListButton(c) : ""}
              ${dossierBtn}
              ${recipeBtn}
              ${weatherBtn}
              <button class="secondary tiny" data-on-click="addToDraft(${esc(JSON.stringify(c.id))})">+ Add to draft</button>
              ${collapseBtn}
              ${dismiss}
            </div>
            <button class="lead-flip-hint back" data-on-click="leadFlipFrom(this)">⟲ ${esc(t("Back"))}</button>
            <!-- the Back button intentionally omits ",event": leadFlip's own
                 interactive-descendant guard (ev.target.closest("button,a,...")) would
                 always match the button ITSELF (ev.target IS the button), silently
                 blocking every flip-back click. Passing no event makes the guard's
                 "ev &&" check false, so it falls straight to the toggle -- exactly what
                 a dedicated, single-purpose flip-back control should do. -->
          </div>
        </div></div>`;
    }

    // The global "Show method" toggle was retired (P2-2, 2026-06-19): each Lead's
    // method + "why" now live behind a per-card "?" affordance (cardHtml -> infoBlock).

    // Reasons offered when dismissing a Lead (the evidence-tier feedback loop). The chip
    // KEYS are stable identifiers; only the labels translate. A free-text box captures
    // anything the chips don't cover.
    function _leadDismissReasons() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return [
        ["not-relevant", t("Not relevant")],
        ["already-knew", t("Already knew this")],
        ["too-noisy", t("Too noisy / repetitive")],
        ["not-useful", t("Not useful")],
        ["disagree", t("I don't think this holds")],
      ];
    }
    // Dismissing a Lead offers an OPTIONAL reason (POST /api/signals/dismiss-reason). The
    // reason is recorded SEPARATELY from the dismissed-id set, so a failed record never
    // blocks the (unchanged) dismissal mechanic (_dismissCardNow). A chip dismisses with
    // that reason; the text box + Dismiss confirm with typed text; "Dismiss" with an empty
    // box is a valid skip (an explicit "dismissed, no reason" — nothing is sent).
    function dismissCard(id, type) {
      const el = document.querySelector(`.card[data-card="${id}"]`);
      const acts = el && el.querySelector(".acts");
      if (!acts) { _dismissCardNow(id); return; }               // no card back — just dismiss
      if (acts.querySelector(".lead-dismiss-form")) return;     // already open
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const form = document.createElement("div");
      // Every word in the form is held (row 367) and follows a language switch; the marker keeps the walker off the
      // placeholder the Dismiss button's render writes.
      form.setAttribute("data-i18n-dyn", "");
      form.className = "lead-dismiss-form";
      form.style.cssText = "margin-top:6px;width:100%";
      form.addEventListener("click", (e) => e.stopPropagation());   // never flip the card while choosing
      const label = document.createElement("div");
      label.className = "hint"; ooLive(label, () => t("Why dismiss? (optional)"));
      const chips = document.createElement("div");
      chips.className = "lead-dreasons"; chips.style.cssText = "display:flex;flex-wrap:wrap;gap:4px;margin:4px 0";
      _leadDismissReasons().forEach(([k, lbl]) => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "ghost tiny";
        ooLive(b, () => { const r = _leadDismissReasons().find(x => x[0] === k); return r ? r[1] : lbl; });
        b.addEventListener("click", (e) => { e.stopPropagation(); _leadDismissWith(id, type, k); });
        chips.appendChild(b);
      });
      const row = document.createElement("div");
      row.className = "row"; row.style.cssText = "gap:6px";
      const inp = document.createElement("input");
      inp.className = "lead-dreason-text"; inp.type = "text";
      inp.style.flex = "1";
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.stopPropagation(); _leadDismissWith(id, type, inp.value.trim()); }
      });
      const go = document.createElement("button");
      go.type = "button"; go.className = "ghost tiny";
      ooLive(go, () => { inp.placeholder = t("Add a reason…"); return t("Dismiss"); });
      go.addEventListener("click", (e) => { e.stopPropagation(); _leadDismissWith(id, type, inp.value.trim()); });
      row.appendChild(inp); row.appendChild(go);
      form.appendChild(label); form.appendChild(chips); form.appendChild(row);
      acts.appendChild(form);
      inp.focus();
    }
    function _leadDismissWith(id, type, reason) {
      // Record the OPTIONAL reason (best-effort — never blocks the dismissal); a blank
      // reason is a valid skip and is not sent.
      if (reason) {
        api("/api/signals/dismiss-reason", {method: "POST",
          body: JSON.stringify({card_id: id, reason: reason, card_type: type || null})}).catch(() => {});
      }
      _dismissCardNow(id);
    }
    async function _dismissCardNow(id) {
      try {
        await api("/api/briefing/dismiss", {method:"POST", body: JSON.stringify({id})});
        const el = document.querySelector(`.card[data-card="${id}"]`);
        // R685: the card's place keeps a one-line note with an Undo button (POST /api/briefing/restore).
        if (el && typeof ooCardDismissedUndo === "function") ooCardDismissedUndo(el, id); else if (el) el.remove();
      } catch (e) { toast(_failMsg("Could not dismiss: {error}", e), "err"); }
    }

    // --- Local link preview (invariant #6 extension) ---------------------------
    // The database extraction for an outbound URL, shown BEFORE leaving the
    // machine; the outbound anchor's text IS the full address, and clicking it
    // still passes the external-link confirm (invariant #7) — layered consent.
    //
    // extLink(): the ONE way to render an outbound "source ↗" link anywhere
    // (invariant #6e — search rows, markets, law, events, insights, reader…).
    // It never jumps straight out: it opens the local preview first. Use this
    // for every external source link so none can regress to a bare jump.
    // evidence-links-contrast-and-no-underline (P1): these links rendered at
    // 2.41:1 with no underline (axe: link-in-text-block) -- color alone is
    // insufficient distinction per WCAG 1.4.1. The shared "ext-link" class
    // (app.css) adds a permanent underline, since this IS the one shared
    // chokepoint every evidence link renders through.
    function extLink(url, label, cls, style) {
      const u = safeUrl(url);
      const classes = cls ? `ext-link ${cls}` : "ext-link";
      return `<a class="${classes}"${style ? ` style="${style}"` : ""} href="${esc(u)}" rel="noopener" `
        + `data-on-click="ooPrevent(event);openLinkPreview(${esc(JSON.stringify(u))})" `
        + `title="Opens the local preview first — what your database knows about this link">`
        + `${esc(label)}</a>`;
    }
    async function openLinkPreview(url) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const dlg = $("link-preview"), body = $("lp-body"), out = $("lp-out");
      if (!dlg) { window.open(url, "_blank", "noopener"); return false; }
      // Held (row 367): every line below is drawn again in the new language if it changes while the preview is open.
      ooLive(body, () => t("Loading…")); out.innerHTML = "";
      dlg.showModal();
      try {
        const d = await api("/api/links/preview?url=" + encodeURIComponent(url));
        ooLiveHtml(body, () => {
          const rows = [`<div class="muted small">${esc(d.domain)}</div>`];
          if (d.local_article) {
            rows.push(`<div>${esc(t("A stored local copy exists — read it without going online:"))} <a href="${esc(d.local_article.reader_url)}" target="_blank" rel="noopener">${esc(d.local_article.title || "")}</a></div>`);
          }
          if (d.known_source) {
            rows.push(`<div>${esc(t("Known source in your catalog:"))} <b>${esc(d.known_source.name)}</b>${d.known_source.country ? ` <span class="muted">(${ooCountryCell(d.known_source.country)})</span>` : ""}</div>`);
          }
          rows.push(`<div>${esc(t("Articles in your corpus citing this URL:"))} <b>${d.cited_by_articles}</b></div>`);
          // Row 99: articles whose own outlet carries this link on most of its pages are counted apart, not dropped.
          if (d.furniture_articles) rows.push(`<div class="muted small" title="${esc(t("A link counts as an outlet's page furniture (a footer, app or subscription link) when at least half of the articles stored from that source carry it, and the source has at least 20 stored articles. Measured on your corpus."))}">${esc(t("Articles that carry it only as their outlet's page furniture (not counted):"))} <b>${d.furniture_articles}</b></div>`);
          if ((d.citing_examples || []).length) {
            rows.push(`<div class="muted small">${d.citing_examples.map(x => `<a href="/api/articles/${x.article_id}/view" target="_blank" rel="noopener">${esc(x.title || ("#" + x.article_id))}</a>`).join(" · ")}</div>`);
          }
          if (d.law_document) rows.push(`<div>${esc(t("Tracked law document:"))} <b>${esc(d.law_document.title)}</b> <span class="muted">(${ooCountryCell(d.law_document.jurisdiction)})</span></div>`);
          if (d.wiki_page) rows.push(`<div>${esc(t("Watched Wikipedia page:"))} <b>${esc(d.wiki_page.title)}</b> <span class="muted">(${esc(d.wiki_page.wiki)})</span></div>`);
          if (d.keywords && d.keywords.length) rows.push(`<div class="muted small">${esc(t("Top keywords of the local copy:"))} ${d.keywords.map(esc).join(", ")}</div>`);
          if (!d.local_article && !d.known_source && !d.cited_by_articles && !d.furniture_articles) rows.push(`<div class="muted">${esc(t("No local record of this link yet."))}</div>`);
          rows.push(`<div class="muted small" style="margin-top:4px" title="${esc(ooSaidText(d, "method"))}">${esc(t("Built from your local database only — no network call."))}</div>`);
          return rows.join("");
        });
        ooLiveHtml(out, () => `<div class="muted small">${esc(t("The transparent outbound link — its text is the full address; opening it leaves this machine:"))}</div>` +
          `<a href="${esc(safeUrl(d.url))}" target="_blank" rel="noopener noreferrer" style="word-break:break-all">${esc(d.url)}</a>`);
      } catch (e) {
        body.innerHTML = `<div class="note err">${esc(e.message)}</div>`;
        out.innerHTML = `<a href="${esc(safeUrl(url))}" target="_blank" rel="noopener noreferrer" style="word-break:break-all">${esc(url)}</a>`;
      }
      return false;
    }

    // --- Weather corroboration (if-this-then-SUGGEST, 2026-06-12) -------------
    // The card only OFFERS the check; this click is the consent moment. The
    // fetch is one bounded (place, window) reanalysis slice through the same
    // ethical fetch path as everything else; failures render the honest
    // transport verdict, results render per-variable (one chart per unit —
    // mixed units on one axis would be a fabricated comparison).
    // R675/R683: a place is personal, so EVERY weather fetch asks, naming the rounded place
    // and the host it goes to. When the app is offline that is the ONE consent popup
    // (invariant #14); when it is already online that popup would not open, so a plain
    // confirmation naming the same things stands in for it. The rounding shown is the one
    // the server applies (src/weather/openmeteo.py round_place). Shared by the Home card,
    // the Claim Workspace and the Climate tab's "Your place".
    const OO_WEATHER_HOST = "archive-api.open-meteo.com";
    // The server's rounding, operation for operation (round_place in src/weather/openmeteo.py):
    // floor(x*10 + 0.5)/10, so a tie such as 0.25 reads 0.3 on both sides.
    function ooRoundPlace(v) {
      const r = Math.floor(Number(v) * 10 + 0.5) / 10;
      return Object.is(r, -0) ? 0 : r;
    }
    async function ooAskToSendPlace(lat, lon, opts) {
      opts = opts || {};
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
      const r1 = (x) => fmtNum(ooRoundPlace(x), 1);
      const ask = tf("Send the place {lat}, {lon} (rounded to 0.1 degree) and the dates to {host}",
        {lat: r1(lat), lon: r1(lon), host: OO_WEATHER_HOST});
      if (typeof ensureOnline !== "function") return false;  // fails closed: no popup, nothing sent
      // Only these two options reach the popup (never skipDialog). ensureOnline asks the confirmation itself
      // when it finds the app already online, on the one read that decided there was no popup.
      const shadow = opts.shadow ? String(opts.shadow) : "";
      return !!(await ensureOnline(ask, {shadow: shadow, confirmIfOnline: shadow ? ask + "\n\n" + shadow : ask}));
    }

    // The second line of the weather question: the dates that would be sent, in the reader's language when asked.
    function _wxDatesSentLine(start, end) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
      return tf("Dates sent: {start} to {end}.", {start: start, end: end});
    }
    async function cardWeatherFetch(id) {
      const c = _briefCards[id]; if (!c) return;
      const sig = c.signal || {};
      const box = document.getElementById("wx-" + id); if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const body = {
        lat: sig.lat, lon: sig.lon,
        start_date: sig.window_start, end_date: sig.window_end,
        variables: String(sig.variables || "").split(",").filter(Boolean),
        label: sig.rule_label || c.title
      };
      ooLive(box, () => t("Loading…"));   // held until the slice is drawn (row 367)
      try {
        // A slice already held is read from this machine first: nothing is sent and nothing is asked,
        // in airplane mode too (R683). Only a slice not held leads to the question.
        const q = new URLSearchParams({lat: String(sig.lat), lon: String(sig.lon), start_date: body.start_date,
          end_date: body.end_date, variables: body.variables.join(","), label: body.label || ""});
        if (!body.variables.length) { q.delete("variables"); delete body.variables; }  // the route's default set, as before
        const held = await api("/api/weather/context/held?" + q.toString());
        if (held && held.held) { renderWeatherContext(box, held, sig); return; }
        box.textContent = "";
        // The place, the dates and the host are named before anything is sent.
        if (!await ooAskToSendPlace(sig.lat, sig.lon, {shadow: _wxDatesSentLine(body.start_date, body.end_date)})) return;
        ooLive(box, () => t("Loading…"));
        const d = await api("/api/weather/context", {method: "POST", body: JSON.stringify(Object.assign({}, body, {consent: true}))});
        renderWeatherContext(box, d, sig);
      } catch (e) {
        box.innerHTML = `<div class="note err">${esc(e.message)}</div>`;
      }
    }

    // The daily reanalysis variables the weather endpoint allows (src/weather/openmeteo.py
    // ALLOWED_DAILY), in words. A key not listed here is shown as it came.
    const _WX_VAR_LABELS = {
      temperature_2m_max: "Daily highest temperature",
      temperature_2m_min: "Daily lowest temperature",
      precipitation_sum: "Daily precipitation",
      rain_sum: "Daily rain",
      snowfall_sum: "Daily snowfall",
      wind_speed_10m_max: "Daily highest wind speed",
      wind_gusts_10m_max: "Daily strongest gust",
    };
    function _wxVarLabel(k, t) { return _WX_VAR_LABELS[k] ? t(_WX_VAR_LABELS[k]) : k; }

    // The closed set of fetch verdicts the weather route can answer with (src/markets/csv_feeds.py
    // classify_fetch_failure + parse-failed in src/weather/openmeteo.py). One node joins the verdict to the
    // server's English note, so the i18n walker (exact-match text nodes only) never sees the word alone:
    // it goes through t() here. A verdict this page has no word for is shown as the route sent it.
    const _WX_VERDICT_WORDS = ["robots-disallowed", "robots-unavailable", "offline", "dead-series", "http-error",
      "refused", "unreachable", "fetch-failed", "parse-failed"];
    function _wxVerdictLabel(v, t) {
      return _WX_VERDICT_WORDS.indexOf(v) !== -1 ? t(v) : String(v || "");
    }

    function renderWeatherContext(box, d, sig) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (!d || !d.ok) {
        const verdict = d ? `${_wxVerdictLabel(d.verdict, t)} — ${d.verdict_note || ""}` : "";
        box.innerHTML = `<div class="note err"><b>${esc(t("Weather fetch refused:"))}</b> <span>${esc(verdict)}</span></div>`;
        return;
      }
      const days = (d.daily && d.daily.time) || [];
      const vars = Object.keys(d.daily || {}).filter(k => k !== "time");
      let html = "";
      vars.forEach(k => {
        // The variable's name in words; the upstream key stays in the hover.
        html += `<div class="muted" style="margin:4px 0 2px" title="${esc(k)}">${esc(_wxVarLabel(k, t))}${d.units && d.units[k] ? " (" + esc(d.units[k]) + ")" : ""}</div><div class="wx-chart" data-var="${esc(k)}"></div>`;
      });
      const prov = d.provenance || {};
      const facts = [
        prov.fetched_at ? ooIsoDateTime(prov.fetched_at) + " UTC" : "",
        d.cached ? t("cached copy") : "",
        (sig && sig.geocode) ? `geocode: ${sig.geocode}` : ""
      ].filter(Boolean).join(" · ");
      html += `<div class="muted small" style="margin-top:4px"><span title="${esc(prov.requested_url || "")}">${esc(t("Open-Meteo reanalysis (CC BY 4.0): a model estimate for this place and window — corroboration, never proof."))}</span> <span>${esc(facts)}</span></div>`;
      box.innerHTML = html;
      box.querySelectorAll(".wx-chart").forEach(el => {
        const k = el.getAttribute("data-var");
        const pts = days.map((dt, i) => ({t: dt, v: (d.daily[k] || [])[i]})).filter(p => p.v != null);
        if (pts.length) {
          try { ooChart(el, [{label: _wxVarLabel(k, t), unit: (d.units && d.units[k]) || "", points: pts}], {height: 120}); }
          catch (_e) { el.textContent = pts.map(p => `${p.t}: ${p.v}`).join("  "); }
        } else {
          el.innerHTML = `<span class="muted small">${esc(t("No values were returned for this variable and window."))}</span>`;
        }
      });
    }

    // -- The newsletter draft (card → reproducible Markdown) ---------------- //
    async function addToDraft(id) {
      const card = _briefCards[id];
      if (!card) return;
      try {
        const d = await api("/api/briefing/draft/add", {method:"POST", body: JSON.stringify({card})});
        updateDraftCount(d.items.length);
        // Clickable (maintainer-ruled 2026-06-10): the confirmation IS the way in.
        toast("Added to draft — click to open it.", "ok", () => { showTab("home"); openDraft(); });
      } catch (e) { toast(_failMsg("Could not add to draft: {error}", e), "err"); }
    }
    async function refreshDraftCount() {
      try { const d = await api("/api/briefing/draft"); updateDraftCount((d.items||[]).length);
        const t = $("draft-title"); if (t && d.title) t.value = d.title; }
      catch (e) { /* draft is optional */ }
    }
    function updateDraftCount(n) { const el = $("draft-count"); if (el) el.textContent = n; }

    async function openDraft() {
      $("draft-panel").hidden = false;
      await renderDraft();
      $("draft-panel").scrollIntoView({behavior:"smooth", block:"start"});
    }
    function closeDraft() { $("draft-panel").hidden = true; }

    async function renderDraft() {
      const box = $("draft-items");
      try {
        const d = await api("/api/briefing/draft");
        updateDraftCount((d.items||[]).length);
        const t = $("draft-title"); if (t) t.value = d.title || "";
        if (!d.items || !d.items.length) { box.innerHTML = '<div class="muted">No Leads pinned yet. Use “+ Add to draft” on a briefing Lead.</div>'; return; }
        box.innerHTML = d.items.map(it => {
          const c = it.card;
          return `<div class="draft-item" data-id="${esc(c.id)}">
            <div class="di-body">
              <div class="di-title">${esc(cardTitle(c))}</div>
              <div class="hint" style="margin-top:2px">${esc(cardText(c, "summary"))}</div>
              <textarea placeholder="Your note (ships in the export)…" data-on-change="saveDraftItemNote(${esc(JSON.stringify(c.id))}, this.value)">${esc(it.note||"")}</textarea>
            </div>
            <button class="ghost tiny" data-on-click="removeDraftItem(${esc(JSON.stringify(c.id))})">Remove</button>
          </div>`;
        }).join("");
      } catch (e) { box.innerHTML = '<div class="muted">Could not load the draft.</div>'; }
    }
    async function removeDraftItem(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Remove this item, and any note you wrote on it, from the briefing draft?"))) return;
      try { const d = await api("/api/briefing/draft/" + encodeURIComponent(id), {method:"DELETE"});
        updateDraftCount((d.items||[]).length); renderDraft(); } catch (e) { toast(e.message, "err"); }
    }
    async function saveDraftItemNote(id, note) {
      try { await api("/api/briefing/draft/note", {method:"PUT", body: JSON.stringify({id, note})}); }
      catch (e) { toast(_failMsg("Could not save note: {error}", e), "err"); }
    }
    async function saveDraftTitle() {
      try { await api("/api/briefing/draft/title", {method:"PUT", body: JSON.stringify({title: $("draft-title").value})}); }
      catch (e) { toast(e.message, "err"); }
    }
    async function clearDraft() {
      if (!confirm("Clear all pinned Leads from the draft?")) return;
      try { await api("/api/briefing/draft/clear", {method:"POST"}); updateDraftCount(0); renderDraft(); }
      catch (e) { toast(e.message, "err"); }
    }
    function exportDraft() { window.open("/api/briefing/draft/export.md", "_blank"); }
    async function copyDraft() {
      try {
        const md = await (await fetch("/api/briefing/draft/export.md")).text();
        await navigator.clipboard.writeText(md);
        toast("Draft Markdown copied to clipboard.");
      } catch (e) { toast(_failMsg("Could not copy: {error}", e), "err"); }
    }

    // ===================================================================== //
    //  SOURCE INTEGRITY & ANTI-AMPLIFICATION (§6) — propose → you dispose     //
    // ===================================================================== //
    async function cardCollapse(signature, apply) {
      try {
        await api("/api/integrity/collapse/" + (apply ? "apply" : "revert"),
          {method:"POST", body: JSON.stringify({signature})});
        toast(apply ? "Collapsed to one actor (reversible)." : "Expanded — raw equal view restored.");
        await refreshBriefing();            // counts that measure consensus now reflect the choice
      } catch (e) { toast(_failMsg("Could not update collapse: {error}", e), "err"); }
    }

    function loadIntegrity() { loadMineAnnotations(); loadAuthors(); loadAnnotationKeyNote(); }

    async function loadActors() {
      const box = $("actors-list");
      box.innerHTML = '<div class="muted">Scanning recent corpus for coordination…</div>';
      try {
        const d = await api("/api/integrity/actors");
        if (!d.actors || !d.actors.length) {
          box.innerHTML = '<div class="muted">No coordinated near-duplicate clusters found in the recent window.</div>'; return;
        }
        box.innerHTML = `<p class="hint">${ooSaidHtml(d, "caveat")}</p>` + d.actors.map(a => {
          const members = a.sources.map(esc).join(", ");
          const btn = a.applied
            ? `<button class="secondary tiny" data-on-click="collapseAction(${esc(JSON.stringify(a.signature))}, false)">Expand (revert)</button>`
            : `<button class="secondary tiny" data-on-click="collapseAction(${esc(JSON.stringify(a.signature))}, true)">Apply collapse</button>`;
          const flag = a.applied ? '<span class="pill ok">collapsed</span> ' : '<span class="pill warn">annotated only</span> ';
          return `<div class="panel" style="background:var(--panel2); margin-top:8px">
            ${flag}<b>${a.size} sources</b> · ${a.shared_stories} shared story(ies)
            ${a.shared_hosts && a.shared_hosts.length ? "· host "+esc(a.shared_hosts[0]) : ""}
            ${a.median_span_hours!=null ? "· ~"+a.median_span_hours+"h span" : ""}
            <div class="hint" style="margin-top:4px">${members}</div>
            <div class="acts" style="margin-top:6px">${btn}</div></div>`;
        }).join("");
      } catch (e) { box.innerHTML = '<div class="muted">Could not scan: ' + esc(e.message) + '</div>'; }
    }
    async function collapseAction(sig, apply) {
      try { await api("/api/integrity/collapse/" + (apply?"apply":"revert"), {method:"POST", body: JSON.stringify({signature: sig})});
        loadActors(); } catch (e) { toast(e.message, "err"); }
    }
    async function revertAllCollapse() {
      try { await api("/api/integrity/collapse/revert_all", {method:"POST"}); toast("All collapses reverted."); loadActors(); }
      catch (e) { toast(e.message, "err"); }
    }

    async function loadProfile() {
      const src = $("prof-source").value.trim(); if (!src) return;
      const out = $("profile-out");
      out.innerHTML = '<div class="muted">Measuring…</div>';
      try {
        const p = await api("/api/integrity/profile?source=" + encodeURIComponent(src));
        const d = p.dimensions;
        const dim = (title, body, m, c) => `<div class="panel" style="background:var(--panel2); margin-top:8px">
          <b>${esc(title)}</b><div style="margin-top:4px">${body}</div>
          <div class="hint" style="margin-top:4px"><i>Method:</i> ${esc(m)}<br><i>Caveat:</i> ${esc(c)}</div></div>`;
        const co = d.coordination, nv = d.novelty, oc = d.output_capacity, tr = d.transparency, rec = d.track_record;
        out.innerHTML =
          `<p class="hint"><b>No composite score</b> — these are independent measured dimensions you weigh yourself.</p>` +
          dim("Coordination", co.is_member ? `Member of ${co.actors.length} detected actor(s).` : "No coordination detected.", co.method, co.caveat) +
          dim("Novelty (originates vs echoes)", nv.mean_ratio==null ? "Not enough data." : `Mean novelty <b>${nv.mean_ratio}</b> over ${nv.n} articles.`, nv.method, nv.caveat) +
          dim("Output capacity", `${oc.articles} articles · ~${oc.per_day}/day (corpus median ${oc.corpus_median_per_day}/day).`, oc.method, oc.caveat) +
          dim("Transparency", `${tr.country?ooCountryCell(tr.country):"?"} · ${tr.language?ooLangCell(tr.language):"?"} · ownership: ${(tr.ownership_tags||[]).map(esc).join(", ")||"—"} · leaning: ${(tr.leaning_tags||[]).map(esc).join(", ")||"—"}`, tr.method, tr.caveat) +
          dim("Track record", `${rec.total_articles} articles in your corpus.`, rec.method, rec.caveat);
      } catch (e) { out.innerHTML = '<div class="muted">' + esc(e.message) + '</div>'; }
    }

    // -- Row 1028 (R1024): state files of the user's own kept aside ---------- //
    // An annotations, collapse or dismissed-cards file that could not be read is never read as empty: it is kept under a dated
    // name beside the file and a fresh one starts. Home says so, by name, until the user moves or deletes the copy. Read once per
    // Home load; never polled. Built as nodes: the names come from the data folder.
    let _setAsideLast = null;
    async function loadSetAsideNotice() {
      try { _setAsideLast = await api("/api/system/set-aside-files"); } catch (_e) { _setAsideLast = null; }
      setAsideRepaint();
    }
    const _SET_ASIDE_KIND = {
      annotations: "your annotations",
      collapse: "your applied collapses",
      dismissed: "your dismissed cards",
      dismiss_reasons: "your dismissal reasons",
    };
    function setAsideRepaint() {
      const host = $("home-set-aside");
      if (!host) return;
      const copies = (_setAsideLast && Array.isArray(_setAsideLast.copies)) ? _setAsideLast.copies : [];
      if (!copies.length) { host.hidden = true; host.textContent = ""; return; }
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, vars) => String(x).replace(/\{(\w+)\}/g, (m, k) => (vars && k in vars ? String(vars[k]) : m)));
      const nodes = copies.map((c) => {
        const d = document.createElement("div");
        d.textContent = tf("The file holding {what} could not be read, so it was kept as {name} in your data folder. Nothing in it was deleted, and a fresh file was started. Move or delete the copy once you have looked at it; this line goes away then.",
          {what: t(_SET_ASIDE_KIND[c.kind] || "your settings"), name: "\u2068" + String(c.kept_as) + "\u2069"});
        return d;
      });
      host.replaceChildren(...nodes);
      host.hidden = false;
    }

    // -- Crowdsourced annotations (web of trust) ---------------------------- //
    async function addAnnotation() {
      const target = $("anno-target").value.trim(), kind = $("anno-kind").value, value = $("anno-value").value.trim();
      if (!target || !value) { toast("Target and value are required.", "err"); return; }
      try { await api("/api/annotations/mine", {method:"POST", body: JSON.stringify({target, kind, value})});
        $("anno-value").value = ""; loadMineAnnotations(); toast("Annotation added."); }
      catch (e) { toast(ooServerText(e.message), "err"); }
    }
    async function loadMineAnnotations() {
      const box = $("anno-mine");
      try {
        const d = await api("/api/annotations/mine");
        // Row 1028 (R1024): an annotations file that could not be read was kept aside under a dated name, never emptied; say so, by name,
        // until the user moves or deletes the copy. And a file that cannot be read just now is not "No annotations yet".
        const note = _annoSetAsideNode(d);
        if (d.unavailable) { box.innerHTML = '<div class="muted">' + esc(_annoT("Your annotations could not be read just now. Nothing was changed; open this panel again in a moment.")) + '</div>'; if (note) box.prepend(note); return; }
        if (!d.annotations || !d.annotations.length) { box.innerHTML = '<div class="muted">' + esc(_annoT("No annotations yet.")) + '</div>'; if (note) box.prepend(note); _annoHeldQuestion(box); return; }
        // Row 1079 (R1033): one that came from a backup this installation did not sign carries the imported mark, shown beside it.
        const mark = '<span class="chip" title="' + esc(_annoT("From a backup this installation did not sign. Your exports never sign it as yours.")) + '">'
          + esc(_annoT("marked imported")) + '</span> ';
        box.innerHTML = d.annotations.map((a, i) =>
          `<div class="draft-item"><div class="di-body">${a.imported === true ? mark : ""}<b>${esc(a.target)}</b> · <span class="chip">${esc(a.kind)}</span> ${esc(a.value)}
            ${a.note ? '<div class="hint">'+esc(a.note)+'</div>' : ''}</div>
            <button class="ghost tiny" data-on-click="removeAnnotation(${i})">Remove</button></div>`).join("");
        if (note) box.prepend(note);
      } catch (e) { box.innerHTML = '<div class="muted">Could not load.</div>'; }
      _annoHeldQuestion(box);
    }
    // Row 1079 (R1033): annotations a backup this installation did not sign would have added to yours are held, never added on their own.
    // One question names how many and asks; "No" (focused first) lets them go, "Add as imported" adds them with the imported mark.
    async function _annoHeldQuestion(box) {
      let n = 0, digest = null;
      try {
        const w = await api("/api/annotations/withheld-mine");
        n = Number(w.count) || 0;
        digest = typeof w.digest === "string" ? w.digest : null;
      } catch (_e) { return; }
      if (!box) return;
      box.querySelectorAll(".withheld-mine").forEach((x) => x.remove());  // a second load in flight never shows the question twice
      if (!n) return;
      const el = document.createElement("div");
      el.className = "draft-item withheld-mine";
      el.setAttribute("role", "group");
      const body = document.createElement("div");
      body.className = "di-body";
      const q = document.createElement("p");
      q.textContent = _annoTf("{count} annotations from a backup this installation did not sign were not added to yours. Add them, marked as imported?", {count: n});
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = _annoT("An annotation marked imported stays in your list and in lookups, labelled as imported, and your exports never sign it as yours.");
      body.append(q, hint);
      const no = document.createElement("button");
      no.className = "ghost tiny";
      no.textContent = _annoT("No");
      no.addEventListener("click", () => answerHeldAnnotations(n, false, digest));
      const yes = document.createElement("button");
      yes.className = "tiny";
      yes.textContent = _annoT("Add as imported");
      yes.addEventListener("click", () => answerHeldAnnotations(n, true, digest));
      el.append(body, no, yes);
      box.prepend(el);
      if (box.offsetParent) no.focus({preventScroll: true});  // the default answer is No (only on a panel that is showing)
    }
    async function answerHeldAnnotations(count, apply, digest) {
      try {
        const r = await api("/api/annotations/withheld-mine", {method: "POST", body: JSON.stringify({count, apply: apply === true, digest})});
        toast(apply === true ? _annoTf("Added as imported: {count}.", {count: r.added || 0})
          : _annoT("Not added. The backup they came from still holds them."));
      } catch (e) { toast(ooServerText(e.message), "err"); }
      loadMineAnnotations();
    }
    function _annoT(x) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(x) : x; }
    function _annoTf(x, v) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(x, v) : String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? String(v[k]) : m));
    }
    // Row 1028: the kept copies of an annotations file that could not be read, each by its name in the data folder.
    // Built as a node with textContent, so nothing in a file name is ever read as HTML.
    function _annoSetAsideNode(d) {
      const copies = (d && Array.isArray(d.set_aside)) ? d.set_aside : [];
      if (!copies.length) return null;
      const el = document.createElement("div");
      el.className = "hint card-caveat";
      el.setAttribute("role", "status");
      el.textContent = _annoTf("An earlier annotations file could not be read, so it was kept as {names} in your data folder. Nothing in it was deleted; your new annotations go in a fresh file. Move or delete the copy once you have looked at it.",
        {names: copies.map((c) => String(c.kept_as)).join(", ")});
      return el;
    }
    async function removeAnnotation(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Remove this annotation? This cannot be undone."))) return;
      try { await api("/api/annotations/mine/" + i, {method:"DELETE"}); loadMineAnnotations(); } catch (e) { toast(ooServerText(e.message), "err"); }
    }
    // The "Import bundle…" button opens the hidden file chooser: the one control this clicks is the annotation bundle input (A-004).
    function annoImportPick() { const input = $("anno-import"); if (input) input.click(); }
    // A POST (R694): the export signs the bundle, and the first one creates the annotation signing key, so it runs on this
    // click and never from a GET another page could fire. The signed JSON is saved as a file.
    async function exportAnnotations() {
      try {
        // Row 1343: a key that came from a backup signs nothing until the person has said so; the server refuses it too.
        const key = await api("/api/annotations/signing-key");
        _annoKeySeq++;  // this answer is newer than any load still on its way
        if (key.restored && key.ask) {
          _annoKeyNote(key, true);
          if (!key.key) toast(ooServerText(ANNO_KEY_NOT_OPENED), "err");
          return;
        }
        const bundle = await api("/api/annotations/export", {method: "POST"});
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([JSON.stringify(bundle, null, 2)], {type: "application/json"}));
        a.download = "annotations-bundle.json";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 60000);
        // Row 1079: say how many were left out because they carry the imported mark (read after the export; it only informs).
        try {
          const left = ((await api("/api/annotations/mine")).annotations || []).filter((x) => x && x.imported === true).length;
          if (left) toast(_annoTf("{count} annotations marked imported were left out of the signed bundle.", {count: left}));
        } catch (_e) { /* the bundle is saved; the count is only a note */ }
      } catch (e) { toast(_failMsg("Export: {error}", {message: ooServerText(e.message)}), "err"); }
    }
    // Rows 1307 and 1343: the mark on an annotation key that a restore placed, and the question before it first signs an
    // export. Built as nodes with textContent. With `ask`, the choice is shown and nothing in it is preselected: the focus
    // goes to the question, never to one of its buttons.
    const ANNO_NO_PQ_HALF = "{name} was restored without a post-quantum half, because the backup holds none. What it signs is " +
      "signed without a post-quantum half (Ed25519 only, not quantum-resistant) until this installation adds one.";
    const ANNO_KEY_NOT_OPENED = "The annotation signing key that came from a backup could not be opened with the passphrase held here, so nothing was changed.";
    let _annoKeySeq = 0;        // a load that answers after a newer one draws nothing
    let _annoKeyBusy = false;   // an answer is on its way: its buttons stay off however the question is redrawn
    async function loadAnnotationKeyNote() {
      const mine = ++_annoKeySeq;
      let key = null;
      try { key = await api("/api/annotations/signing-key"); } catch (_e) { return; }
      if (mine === _annoKeySeq) _annoKeyNote(key, false);
    }
    // The question is gone from the page: the focus goes back to the button that asked it.
    function _annoKeyFocusBack() {
      const b = document.querySelector('button[data-on-click="exportAnnotations()"]');
      if (b) b.focus();
    }
    let _annoKeyLast = null;  // what is shown, for a language switch: a line with a key in it matches no locale key as it stands
    function _annoKeyNote(key, ask, repaint) {
      const box = $("anno-key");
      if (!box) return;
      _annoKeyLast = {key, ask};
      box.textContent = "";
      if (!key || key.restored !== true) return;
      const line = (text, cls) => { const p = document.createElement("p"); p.className = cls; p.textContent = text; box.append(p); };
      line(_annoT("The key that signs your annotations came from a backup that was restored here."), "card-caveat");
      if (key.key) line(_annoTf("Its public key: {key}", {key: key.key}), "hint anno-key-id");
      else line(_annoT("It cannot be opened with the passphrase held here, so nothing is signed with it."), "card-caveat");
      line(key.backup_key ? _annoTf("That backup says it was signed by the key {key}.", {key: key.backup_key})
        : _annoT("No record here says who signed that backup."), "hint anno-key-id");
      if (key.no_post_quantum_half) line(_annoTf(ANNO_NO_PQ_HALF, {name: "annotations_ed25519.pem"}), "card-caveat");
      if (!ask || !key.key) return;
      const el = document.createElement("div");
      el.className = "draft-item anno-key-choice";
      el.setAttribute("role", "group");
      el.tabIndex = -1;
      const body = document.createElement("div");
      body.className = "di-body";
      const said = [];
      const para = (text, cls) => {
        const p = document.createElement("p");
        if (cls) p.className = cls;
        p.id = "anno-key-p" + said.length;
        said.push(p.id);
        p.textContent = text;
        body.append(p);
      };
      para(_annoT("Sign your exports with the key from the backup, or make a new key?"));
      para(_annoT("Sign with it only if the backup was yours: anyone who can open that backup can sign as the same author."), "hint");
      para(_annoT("A new key makes you a new author to your readers. The key from the backup is removed from this installation; bundles exported earlier can still be verified."), "hint");
      para(_annoT("Your choice is recorded in the custody log."), "hint");
      if (key.timestamped_outside) para(_annoT("Your custody log uses OpenTimestamps, so a fingerprint of that entry is sent to its public servers."), "card-caveat");
      el.setAttribute("aria-labelledby", said[0]);
      el.setAttribute("aria-describedby", said.slice(1).join(" "));  // what each answer means is read with the question
      const button = (text, act) => {
        const b = document.createElement("button");
        b.className = "secondary tiny";
        b.textContent = _annoT(text);
        b.disabled = _annoKeyBusy;
        b.addEventListener("click", act);
        return b;
      };
      el.append(body,
        button("Sign with the key from the backup", () => answerAnnotationKey("use", key.key)),
        button("Make a new key", () => answerAnnotationKey("new", key.key)),
        button("Not now", () => { _annoKeyNote(key, false); _annoKeyFocusBack(); }));
      box.append(el);
      if (!repaint) el.focus();
    }
    function annoKeyRepaint() { if (_annoKeyLast) _annoKeyNote(_annoKeyLast.key, _annoKeyLast.ask, true); }
    async function answerAnnotationKey(choice, key) {
      if (_annoKeyBusy) return;  // one answer, once
      _annoKeyBusy = true;
      document.querySelectorAll("#anno-key button").forEach((b) => { b.disabled = true; });
      let refused = null;
      try {
        await api("/api/annotations/signing-key", {method: "POST", body: JSON.stringify({choice, key})});
      } catch (e) { refused = e; }
      _annoKeyBusy = false;
      if (refused) toast(ooServerText(refused.message), "err");
      // the buttons are off while the answer is on its way, so a focus still on the page's body was theirs
      const at = document.activeElement;
      const theirs = !at || at === document.body || Boolean(at.closest("#anno-key"));
      await loadAnnotationKeyNote();
      if (theirs) _annoKeyFocusBack();  // someone who has moved on keeps their place
      if (!refused) exportAnnotations();
    }
    async function importAnnotations(input) {
      const file = input.files && input.files[0]; if (!file) return;
      try {
        const bundle = JSON.parse(await file.text());
        const r = await api("/api/annotations/import", {method:"POST", body: JSON.stringify({bundle})});
        toast(`Imported ${r.annotations} annotation(s) from ${r.author_id} · ${r.author_name}`);
        loadAuthors();
      } catch (e) { toast(_failMsg("Import failed: {error}", e), "err"); }
      finally { input.value = ""; }
    }
    // An imported author: the whole of their key, then the name they gave themselves.
    function _annoNamed(name, id) {
      return `<code translate="no" dir="ltr" style="overflow-wrap:anywhere">${esc(id || "")}</code> · <bdi translate="no" style="overflow-wrap:anywhere">${esc(name || "")}</bdi>`;
    }
    // R800 / row 339: trust decisions that arrived in a backup another installation signed are withheld. One row per
    // signing key names the key and the count and asks; nothing is applied until the person clicks "Import them", and
    // "No" (focused first) leaves those authors untrusted and the question gone.
    function _withheldTrustHtml(groups) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return (groups || []).map(g => {
        const key = String(g.signer || "").match(/.{1,4}/g).join(" ");
        const sig = esc(JSON.stringify(g.signer)), n = Number(g.count) || 0;
        const ids = esc(JSON.stringify((g.authors || []).map(a => String(a.author_id))));
        return `<div class="draft-item withheld-trust" role="group"><div class="di-body">
          <p>${esc(tf("Trust decisions signed with a key this installation did not make were not applied (count: {count}). Import them too?", {count: n}))}</p>
          ${(g.authors || []).map(a => `<p>${_annoNamed(a.author_name, a.author_id)}</p>`).join("")}
          <p class="hint">${esc(t("Its signing key:"))} <code dir="ltr">${esc(key)}</code></p>
          <p class="hint">${esc(t("Its signature shows the backup is unchanged since it was signed, not who signed it. Import them only if you know that installation is yours or someone you trust."))}</p></div>
          <button class="ghost tiny" data-autofocus data-on-click="answerWithheldTrust(${sig}, ${n}, false, ${ids})">${esc(t("No"))}</button>
          <button class="tiny" data-on-click="answerWithheldTrust(${sig}, ${n}, true, ${ids})">${esc(t("Import them"))}</button></div>`;
      }).join("");
    }
    async function answerWithheldTrust(signer, count, apply, authors) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      try {
        const r = await api("/api/annotations/withheld-trust", {method: "POST", body: JSON.stringify({signer, count, apply: apply === true, authors: Array.isArray(authors) ? authors : null})});
        toast(apply === true ? tf("Trust decisions applied: {count}.", {count: r.applied || 0})
          : t("Not imported: those authors stay untrusted. You can still trust any of them in the list."));
      } catch (e) { toast(e.message, "err"); }
      loadAuthors();
    }
    async function loadAuthors() {
      const box = $("anno-authors");
      try {
        const d = await api("/api/annotations/authors");
        let withheld = "";
        try { withheld = _withheldTrustHtml((await api("/api/annotations/withheld-trust")).groups); } catch (_e) { withheld = ""; }
        if (!d.authors || !d.authors.length) { box.innerHTML = '<div class="muted">No imported authors yet.</div>'; return; }
        box.innerHTML = withheld + d.authors.map(a =>
          `<div class="draft-item"><div class="di-body">${_annoNamed(a.author_name, a.author_id)}
            <span class="hint">· ${a.annotations} annotation(s)</span></div>
            <label class="switch" style="margin-top:0"><input type="checkbox" ${a.trusted?"checked":""}
              data-on-change="trustAuthor(${esc(JSON.stringify(a.author_id))}, this.checked)"> trust</label>
            <button class="ghost tiny" data-on-click="removeAuthor(${esc(JSON.stringify(a.author_id))})">Remove</button></div>`).join("");
        const first = box.querySelector(".withheld-trust [data-autofocus]");
        if (first) first.focus({preventScroll: true});  // the default answer is No
      } catch (e) { box.innerHTML = '<div class="muted">Could not load.</div>'; }
    }
    async function trustAuthor(id, trusted) {
      try { await api("/api/annotations/authors/trust", {method:"PUT", body: JSON.stringify({author_id:id, trusted})}); }
      catch (e) { toast(e.message, "err"); }
    }
    async function removeAuthor(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Remove this author and all of their imported annotations? This cannot be undone here; importing their bundle again brings them back."))) return;
      try { await api("/api/annotations/authors/" + encodeURIComponent(id), {method:"DELETE"}); loadAuthors(); }
      catch (e) { toast(e.message, "err"); }
    }
    // Who asserted a claim. Yours is the server's word (`yours`); an imported author is always shown with their key.
    function _annoAsserter(a) {
      if (a.yours === true) return esc(_annoT("you")) + (a.imported === true ? " (" + esc(_annoT("marked imported")) + ")" : "");
      return _annoNamed(a.author, a.author_id);
    }
    async function lookupAnnotations() {
      const target = $("anno-lookup").value.trim(); if (!target) return;
      const box = $("anno-aggregate");
      try {
        const d = await api("/api/annotations/for?target=" + encodeURIComponent(target));
        if (!d.total_assertions) { box.innerHTML = '<div class="muted">No annotations for that source (from you or trusted authors).</div>'; return; }
        box.innerHTML = `<p class="hint">${ooSaidHtml(d, "caveat")}</p>` +
          (d.dissent_kinds.length ? `<p class="hint"><b>Dissent on:</b> ${d.dissent_kinds.map((k) => esc(k || "—")).join(", ")}</p>` : "") +
          d.claims.map(c => `<div class="draft-item"><div class="di-body"><span class="chip">${esc(c.kind || "—")}</span> <b translate="no" style="overflow-wrap:anywhere">${esc(c.value || "—")}</b>
            <div class="hint">asserted by: ${c.asserted_by.map((a) => "<div>" + _annoAsserter(a) + "</div>").join("")}</div></div></div>`).join("");
      } catch (e) { box.innerHTML = '<div class="muted">' + esc(e.message) + '</div>'; }
    }

    // ===================================================================== //
    //  WORLD LAW — change tracking (§5)                                       //
    // ===================================================================== //
    // -- Agenda (world events): subscribe to calendars, filter & group ------ //
