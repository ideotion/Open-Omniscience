/* app-diagnostics.js — diagnostics, sweeps, benches

   Auto-indexing and re-index/cleanup jobs, session forensics, the all-diagnostics
   bundle and P0 validation, the progressive AI sweeps, and the gold-set / model
   bench and AI check surfaces.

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
    async function autoIndexInsights() {
      if (_indexing) return;
      // The status poll (every 6 s) calls this whenever there's a backlog; without
      // a cooldown it re-kicks a fresh drain on every tick — the field-test storm
      // (P0-5: /api/insights/reindex called 1,326×/369 s, each batch a heavy write
      // contending with the live scrape). Ask ONCE, then cool down.
      if (Date.now() < _autoIndexCooldownUntil) return;
      _indexing = true;
      try {
        // THE DRAIN RUNS ON THE SERVER (R600's second PR, src/jobs/insights_backlog.py): this
        // used to be a loop in the tab POSTing /api/insights/reindex batch after batch, so
        // closing the browser stopped it. Now one POST starts the server job, which drains the
        // never-attempted backlog (PRH-01: `never_attempted`, not `remaining`) to the end with
        // the tab closed, ends by itself when the backlog stops shrinking, and shows in the task
        // manager with a Cancel. The "{n} to index" ticker follows from the status poll.
        const r = await api("/api/insights/backlog", {method: "POST"});
        // A backlog that stayed stuck across two whole server drains: the server refuses to
        // restart it for the life of the process, so stop asking for this session.
        if (r && r.reason === "stuck") _autoIndexCooldownUntil = Infinity;
        else _autoIndexCooldownUntil = Date.now() + 60000;
      } catch (_e) { _autoIndexCooldownUntil = Date.now() + 60000; }  /* best-effort */
      finally { _indexing = false; }
    }

    // Maintenance: FORCE-re-index the WHOLE corpus (not just un-indexed articles) —
    // recomputes keywords/metadata with the current engine. Drains stale rows an old
    // engine produced (e.g. pre-markup-strip CSS keywords).
    // Phase 1.1: the whole-corpus re-index runs as a BACKGROUND JOB — it survives a tab
    // close and RESUMES from a persisted cursor (the old client loop restarted from
    // article 0 and stopped when the tab closed). We start it, then poll its status into
    // the shared span; the work keeps going even if we stop polling, and it is
    // pausable/resumable from the task manager. With prune_after the job itself chains
    // prune_orphan_keywords when the pass completes, so the clean-up is ONE server job.
    // (The old client cores _reindexAllLoop/_pruneCore had no caller and were deleted in
    // row 357; /api/insights/reindex-all and /prune-keywords stay as API routes, listed in
    // configs/routes_without_ui.tsv.)
    async function _startReindexJob(pruneAfter, scope, restart) {
      // scope "keywords" (Phase 1.2) re-does the keyword pass only (~2/3 less work);
      // "full" also recomputes when/where/who + sentiment. `restart` discards a paused
      // run's progress and begins again -- the backend continues it by default, so this
      // is only ever sent when the operator chose to start over.
      const sc = scope === "keywords" ? "keywords" : "full";
      const q = `scope=${sc}&prune_after=${pruneAfter ? "true" : "false"}${restart ? "&restart=true" : ""}`;
      try {
        await api(`/api/insights/reindex-job?${q}`, { method: "POST" });
      } catch (_e) { /* 409 = one already running; fall through and poll it */ }
    }
    function _reindexStatusText(s, _report, t) {
      const tal = s.tally || {};
      const bits = [`${fmtNum(tal.reindexed || 0, 0)} ${t("re-indexed")}`];
      if (s.articles_total) bits.push(ooLtrIsolate(`${s.percent || 0}%`));
      // Speed, so a long run can be estimated rather than guessed at. Both rates
      // are measurements over THIS run and are absent until real -- never a 0/h.
      if (s.keywords_per_hour) bits.push(`${fmtNum(Math.round(s.keywords_per_hour), 0)} ${t("keywords/h")}`);
      if (s.articles_per_hour) bits.push(`${fmtNum(Math.round(s.articles_per_hour), 0)} ${t("articles/h")}`);
      if (tal.pruned != null) bits.push(`${fmtNum(tal.pruned || 0, 0)} ${t("unused keywords removed")}`);
      if (s.state === "done") bits.push(t("done"));
      else if (s.state === "paused") bits.push(t("paused"));
      else if (s.state === "error") bits.push(esc(s.error || t("error")));
      return bits.join(" · ");
    }
    function _pollReindexJob(st, t) {
      return _watchJobLine("reindex", "/api/insights/reindex-job/status", null, _reindexStatusText, st, t).settled;
    }

    // THE STATUS LINE FOLLOWS THE JOB, WHEREVER THE JOB IS DRIVEN FROM (the 2026-09-27
    // re-walk, M-7). Each of the three lines below used to be written by ONE loop, started
    // by its own button and ended the moment the job stopped running -- so a Pause and a
    // Resume from the task manager left "paused" on screen through the whole rest of the
    // run and past its end, and a Diagnostics section opened on a paused or running job
    // (after a reload or a restart) showed nothing at all. Now one watcher per line reads
    // the status when the section opens and whenever an action starts; it keeps reading
    // every 2 s while the job runs and, while the section is open, every 8 s while it is
    // paused or parked, so a resume from anywhere is picked up and the final line replaces
    // "paused". A second start KICKS the running watcher instead of starting another loop.
    //
    // Returns the watch: `done` ends with the watch itself, `settled` as soon as a read finds
    // the job NOT running. A button waits on `settled`, so it comes back at a pause exactly
    // as it did when the loop ended there -- the button is how a paused run is continued
    // from here -- while the watch goes on following the job.
    const _jobWatch = {};
    // The reading each job line last drew, so a live language switch can redraw it without
    // a fetch (re-walk N-4): the watch loop ends once its job is done, and nothing else
    // would draw the line again until the fold is reopened.
    const _jobLast = {};
    function _diagSectionOpen() {
      const d = document.querySelector('#set-advanced details.adv-sec[data-adv="diagnostics"]');
      return !!(d && d.open);
    }
    // A fresh `settled` for a new waiter; an earlier waiter's promise resolves with it. The
    // generation stops a read that was already in flight when the waiter arrived (taken
    // before its start reached the server) from releasing it.
    function _armJobSettle(me) {
      const prev = me._settle;
      me.gen = (me.gen || 0) + 1;
      me.settled = new Promise((r) => { me._settle = () => { r(); if (prev) prev(); }; });
    }
    function _settleJob(me) {
      const f = me._settle;
      me._settle = null;
      if (f) f();
    }
    function _watchJobLine(key, statusUrl, reportUrl, render, st, t, quietIdle) {
      const w = _jobWatch[key];
      if (w) {
        if (!quietIdle) { w.quietIdle = false; _armJobSettle(w); }
        if (w.kick) w.kick();
        return w;
      }
      const me = {quietIdle: !!quietIdle, kick: null, done: null, settled: null, _settle: null, gen: 0};
      _armJobSettle(me);
      _jobWatch[key] = me;
      me.done = (async () => {
        try {
          for (;;) {
            const gen = me.gen;
            let s;
            try { s = await api(statusUrl); }
            catch { break; }
            let report = null;
            if (s.state === "done" && reportUrl) {
              try { report = await api(reportUrl); }
              catch (_e) { /* no report yet: the line says "done" and nothing it cannot show */ }
            }
            // Opening the section on a job that never ran says nothing: the line is for a
            // job, and there is none. A refusal is still named, as the button would.
            const idle = !s.state || s.state === "idle" || s.state === "cancelled";
            if (st && !(me.quietIdle && idle && !s.refusal)) _drawJobLine(key, st, render, s, report, t);
            const running = s.state === "running" && !!s.running;
            // A start came in while this read was in flight: read again before deciding.
            if (gen !== me.gen) continue;
            if (!running) _settleJob(me);
            const waiting = !running && (s.state === "paused" || s.state === "running" || !!s.parked_for_exclusive);
            if (!running && !(waiting && _diagSectionOpen())) break;
            await new Promise((r) => { me.kick = r; setTimeout(r, running ? 2000 : 8000); });
            me.kick = null;
          }
        } finally {
          _settleJob(me);
          if (_jobWatch[key] === me) delete _jobWatch[key];
        }
      })();
      return me;
    }
    // Draw a job line and keep the reading it was drawn from, so repaintDiagnosticsJobsFromCache can redraw it in a new
    // language. Every write of a reading into a job line goes through here: one written past it would freeze in the
    // language it was drawn in (row 361: foldKeywords drew a refusal that way).
    function _drawJobLine(key, st, render, s, report, t) {
      st.textContent = render(s, report, t);
      _jobLast[key] = {s, report, render, st, drawn: st.textContent};
    }
    // A job line that shows an error the server or the browser sent, as it was sent: data, not chrome, so nothing here
    // is translated and nothing is kept to redraw. As text, never escaped: textContent shows "&amp;" as typed.
    function _jobLineError(st, e) {
      if (st) st.textContent = String((e && e.message) || e || "");
    }
    // A live language switch (the one oo:langchange listener in app-boot.js): redraw each
    // job line from the reading it last drew, in the new language. Never a fetch. A line
    // that is gone, or that something else has written since (an error, a refusal, a new
    // start), is left alone: the retained reading is no longer what it shows.
    function repaintDiagnosticsJobsFromCache() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      for (const key of Object.keys(_jobLast)) {
        const L = _jobLast[key];
        if (!L.st || !L.st.isConnected || L.st.textContent !== L.drawn) continue;
        L.st.textContent = L.render(L.s, L.report, t);
        L.drawn = L.st.textContent;
      }
    }
    // Called when Settings → Advanced → Diagnostics opens (app-boot.js): one status read per
    // job line, which keeps watching only if that job is running or paused.
    // THE "AGAIN" LINK (R119: one button; sending the last one again is a text link under it, shown only
    // when a finished archive exists, with its age and size). The facts are the server's own (`last_archive`
    // of the job status: two stats, no read of the file), so the page never guesses that one exists and a
    // restart of the app does not lose the link while the file is on disk.
    let _diagAgainLast = null;   // the facts last painted, so a language switch redraws from them (no fetch)
    function _repaintDiagAgain() { if (_diagAgainLast) _paintDiagAgain(_diagAgainLast); }
    function _paintDiagAgain(last) {
      const link = $("all-diag-again");
      if (!link) return;
      _diagAgainLast = (last && last.name) ? last : null;
      if (!last || !last.name) { link.hidden = true; return; }
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const size = (typeof _fmtBytes === "function") ? _fmtBytes(last.bytes) : String(last.bytes);
      const when = (typeof fmtAgo === "function") ? fmtAgo(last.modified) : String(last.modified || "");
      link.textContent = tf("Save the last Diagnostics again ({size}, built {when})", {size, when});
      link.hidden = false;
    }
    // When the Diagnostics section opens: the Thorough box is empty (R124: never remembered, so a run
    // that was thorough once is not thorough the next time by default), and the link shows the last
    // archive. The link is a courtesy line: a status that cannot be read leaves it as it was.
    // THE THOROUGH BOX WARNS BEFORE IT PAUSES COLLECTION (R459, F9 of the 2026-11-07 Windows run: 53 minutes on a large corpus). The line is
    // visible while the box is ticked, never behind a hover: the expected time comes from /api/diagnostics/all-job/estimate (this machine's own
    // scan times scaled by its mention rows, the field medians for a scan never timed here) and says how much of it is measured here.
    function _thoroughNoteText(est, limitMin) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const th = est && est.thorough;
      // S3: an operator limit shorter than the estimate (or with no estimate) is the pause the person will see, so it is what
      // the note states, with the few seconds a stopped scan takes to save its place.
      const known = th && typeof th.est_s === "number" && th.scans > 0;
      if (limitMin > 0 && Number.isFinite(limitMin * 60) && (!known || limitMin < th.est_s / 60)) {
        return tf(
          "With your limit, Thorough pauses collection for at most about {limit} min, plus up to 15 s while a stopped scan saves its place; scans not reached are named in the file.",
          {limit: Math.max(1, Math.round(limitMin))}
        );
      }
      // R757: with no limit of the operator's, Thorough stops starting scans at its default budget; when that is shorter than the
      // estimate (or there is no estimate), the default is the pause the person will see, and the note says so.
      const defMin = th && typeof th.budget_s === "number" && th.budget_s > 0 ? th.budget_s / 60 : 0;
      if (!(limitMin > 0) && defMin > 0 && (!known || defMin < th.est_s / 60)) {
        return tf(
          "Thorough pauses collection for at most about {limit} min, its default limit, plus up to 15 s while a stopped scan saves its place; scans not reached are named in the file.",
          {limit: Math.max(1, Math.round(defMin))}
        );
      }
      if (!th || typeof th.est_s !== "number" || !(th.scans > 0)) {
        return t("Thorough pauses collection while every scan runs, each up to five minutes; this machine could not give an expected time.");
      }
      return tf(
        "Thorough pauses collection for about {minutes} min: {timed} of {total} scans timed on this machine, the rest from field medians. It can take longer; Quick stops after about ten minutes.",
        {minutes: Math.max(1, Math.round(th.est_s / 60)), timed: th.from_this_machine || 0, total: th.scans}
      );
    }
    async function paintThoroughNote() {
      const note = $("diag-thorough-note");
      const box = $("diag-thorough");
      if (!note || !box) return;
      // S3: the operator's scan budget is offered only beside a ticked Thorough box (Quick has its own budget).
      const budgetWrap = $("diag-budget-wrap");
      if (budgetWrap) budgetWrap.hidden = !box.checked;
      if (!box.checked) { note.hidden = true; note.textContent = ""; return; }
      let est = null;
      try { est = await api("/api/diagnostics/all-job/estimate"); } catch (_e) { est = null; }
      if (!box.checked) return;   // unticked while the estimate was coming
      _thoroughEst = est;
      _repaintThoroughLimit();
    }
    let _thoroughEst = null;
    function _repaintThoroughLimit() {
      const note = $("diag-thorough-note");
      const box = $("diag-thorough");
      if (!note || !box || !box.checked) return;
      const budgetEl = $("diag-budget-min");
      const raw = budgetEl ? String(budgetEl.value || "").trim() : "";
      note.textContent = _thoroughNoteText(_thoroughEst, raw ? Number(raw) : 0);
      note.hidden = false;
    }
    let _thoroughNoteBound = false;
    async function diagnosticsPanelOpened() {
      const box = $("diag-thorough");
      if (box) box.checked = false;
      const budgetEl = $("diag-budget-min");
      if (budgetEl) budgetEl.value = "";   // per run, never remembered (the box's own rule)
      if (box && !_thoroughNoteBound) {
        _thoroughNoteBound = true;
        box.addEventListener("change", paintThoroughNote);
        if (budgetEl) budgetEl.addEventListener("input", _repaintThoroughLimit);   // the estimate is not fetched again per key
      }
      paintThoroughNote();
      loadLibraryChangeNotice("diag");   // row 553: read on open, cached server-side, never polled
      try {
        const s = await api("/api/diagnostics/all-job/status");
        _paintDiagAgain(s && s.last_archive);
      } catch (_e) { /* no link rather than a guess */ }
    }

    function watchDiagnosticsJobs() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      _watchJobLine("reindex", "/api/insights/reindex-job/status", null, _reindexStatusText,
        $("reindex-all-status"), t, true);
      _watchJobLine("fold", "/api/insights/keyword-fold-job/status", "/api/insights/keyword-fold-job/report",
        _foldStatusText, $("kw-fold-status"), t, true);
      _watchJobLine("fts", "/api/search/index-job/status", "/api/search/index-job/report",
        _searchReindexStatusText, $("fts-reindex-status"), t, true);
    }


    // ROW 553 (R880 point 4 as ruled 2026-11-29): THE TEXT-ANALYSIS LIBRARIES CHANGED.
    // On the live store a library change re-extracts nothing, so older articles keep the
    // earlier analysis while new ones get the current one, and the counts mix both. This
    // says so, with the real count (or that it could not be read), in Diagnostics for as
    // long as the mix exists and once on Home (dismissible). It STARTS NOTHING: the one
    // button runs the re-analysis only on the user's click. The wording opens with what was
    // observed, never with a cause the app cannot know (an installer rerun or a pip
    // upgrade is not "an update"), and names only the counts the changed libraries feed.
    function ooLibraryChangeLibs(libs, t) {
      const v = (x) => (x == null ? t("not installed") : String(x));
      return (libs || []).map((d) => `${d.name} ${v(d.before)} → ${v(d.after)}`).join(", ");
    }
    // Literal t() calls, so the i18n report finds each word.
    function _libFeedWord(f, t) {
      if (f === "keywords") return t("keywords");
      if (f === "sentiment") return t("sentiment");
      if (f === "languages") return t("deduced languages");
      return null;
    }
    // Pure: the notice's lines and the button's scope, from the endpoint's payload. Null when
    // there is nothing to say (unread, unchanged, or a count of 0 -- the mix is gone).
    function ooLibraryChangeNotice(lc, t, tf) {
      if (!lc || lc.available === false) return null;
      // Row 1003 (R1006): no library change can be named (an install updated from 0.5.0 kept no record of its engine), yet some
      // articles carry a keyword analysis by an engine that is not the current one. Said with the exact count; the button runs a
      // FULL pass, because what differs in that engine is not known. Starts nothing by itself.
      if (!lc.changed) {
        const n = Number(lc.earlier_articles);
        if (!(n > 0)) return null;
        const mixed = Number(lc.current_articles) > 0;  // the mix is said only when both analyses are counted
        return {
          lines: [
            mixed
              ? tf("Some articles carry the keyword analysis of an earlier version of this app, which did not record how it analysed them, and newer ones carry the current analysis, so keyword and sentiment counts may mix both. Articles with the earlier analysis: {n}.", { n: fmtNum(n, 0) })
              : tf("The articles analysed so far carry the keyword analysis of an earlier version of this app, which did not record how it analysed them; articles analysed from now on get the current analysis, so counts will mix both. Articles with the earlier analysis: {n}.", { n: fmtNum(n, 0) }),
            t("Articles with no record of which analysis they carry (analysed before version 0.4.0, or partly analysed again since) are not in this count."),
          ],
          scope: "full",
          sig: "earlier:" + String(lc.current_engine || ""),
        };
      }
      if (lc.articles != null && Number(lc.articles) <= 0) return null;
      const libs = ooLibraryChangeLibs(lc.libraries, t);
      const feeds = (lc.feeds || []).filter((f) => _libFeedWord(f, t) != null);
      const counts = feeds.map((f) => _libFeedWord(f, t)).join(", ");
      const lines = [lc.articles == null
        ? tf("The text-analysis libraries on this computer changed ({libs}). The number of articles analysed with the earlier versions could not be read, so these counts may mix both: {counts}.", { libs, counts })
        : tf("The text-analysis libraries on this computer changed ({libs}). {n} articles were analysed with the earlier versions and newer ones with the current versions, so these counts mix both: {counts}.", { libs, counts, n: fmtNum(Number(lc.articles), 0) })];
      if (feeds.indexOf("languages") !== -1) {
        lines.push(t("Analysing again keeps the language already deduced for each article, so deduced languages stay mixed."));
      }
      // Sentiment is only recomputed by a FULL pass; keywords alone by the keyword pass. A change that
      // feeds ONLY the deduced languages gets no button: a re-index keeps each article's deduction, so it
      // would cost a whole pass, change nothing, and clear the stamps this notice counts from.
      const scope = feeds.indexOf("sentiment") !== -1 ? "full" : (feeds.indexOf("keywords") !== -1 ? "keywords" : null);
      // The signature is the raw versions, never translated text, so a dismissal survives a language switch.
      const sig = JSON.stringify((lc.libraries || []).map((d) => [d.name, d.before, d.after]));
      return { lines, scope, sig };
    }
    const _LIB_CHANGE_DISMISSED = "oo.libchange.dismissed";
    // Row 1003: the earlier-analysis notice keeps its own key, so dismissing one never brings the other back.
    function _libChangeKey(sig) { return String(sig || "").indexOf("earlier:") === 0 ? _LIB_CHANGE_DISMISSED + ".earlier" : _LIB_CHANGE_DISMISSED; }
    function _libChangeDismissed(sig) {
      try { return localStorage.getItem(_libChangeKey(sig)) === sig; } catch (_e) { return false; }
    }
    let _libChangeScope = "keywords";
    const _libChangeLast = {};   // where -> the payload last painted, so a language switch repaints without a fetch
    // where = "home" | "diag". Home shows it once per change (dismissible); Diagnostics
    // shows it for as long as the count is above 0. Read on the panel's open / Home's load
    // only: the endpoint is cached server-side, and nothing here polls.
    async function loadLibraryChangeNotice(where, fresh) {
      let lc = null;
      try { lc = await api("/api/insights/library-change" + (fresh ? "?fresh=true" : "")); } catch (_e) { lc = null; }
      _libChangeLast[where] = lc;
      _paintLibraryChange(where, lc);
    }
    function _paintLibraryChange(where, lc) {
      const host = $(where === "home" ? "home-lib-change" : "diag-lib-change");
      if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, vars) => String(x).replace(/\{(\w+)\}/g, (m, k) => (vars && k in vars ? String(vars[k]) : m)));
      const note = ooLibraryChangeNotice(lc, t, tf);
      if (!note || (where === "home" && _libChangeDismissed(note.sig))) { host.hidden = true; host.textContent = ""; return; }
      _libChangeScope = note.scope;
      // Built as nodes, never as markup: the lines carry library names and versions read from a stored record.
      const div = (txt) => { const d = document.createElement("div"); d.textContent = txt; return d; };
      const button = (cls, handler, label) => {
        const b = document.createElement("button");
        b.className = cls; b.textContent = label; b.addEventListener("click", () => handler(b)); return b;
      };
      const nodes = note.lines.map(div);
      if (where === "home") nodes.push(button("ghost tiny", dismissLibraryChange, t("Dismiss")));
      else if (note.scope) {
        const row = document.createElement("div");
        row.className = "row"; row.style.marginTop = "4px";
        row.appendChild(button("secondary", reanalyseForLibraryChange, t("Analyse every article again")));
        nodes.push(row, div(t("This analyses every article again, not only those analysed with the earlier versions. It runs in the background and can be paused from the task manager; collection keeps running beside it, and both are slower while they share the database.")));
      }
      host.replaceChildren(...nodes);
      host.dataset.sig = note.sig;
      host.hidden = false;
    }
    // The language switch (app-boot.js's one oo:langchange listener): redraw from the payloads last read. Never a fetch.
    function libraryChangeRepaint() {
      for (const where of Object.keys(_libChangeLast)) _paintLibraryChange(where, _libChangeLast[where]);
    }
    function dismissLibraryChange(btn) {
      const host = $("home-lib-change");
      try { if (host && host.dataset.sig) localStorage.setItem(_libChangeKey(host.dataset.sig), host.dataset.sig); } catch (_e) { /* per device, best effort */ }
      if (host) { host.hidden = true; host.textContent = ""; }
    }
    async function reanalyseForLibraryChange(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (!confirm(t("Analyse every article again now? Every article is analysed again, not only those analysed with the earlier versions."))) return;
      if (btn) btn.disabled = true;
      const st = $("reindex-all-status");
      try {
        await _startReindexJob(false, _libChangeScope);
        await _pollReindexJob(st, t);
        loadLibraryChangeNotice("diag", true);
      } catch (e) { _jobLineError(st, e); }
      finally { if (btn) btn.disabled = false; }
    }

    // One-click "Clean up keywords": re-index the whole corpus (drains markup junk)
    // THEN prune the now-orphaned keywords — the recommended order in one action, so
    // the operator doesn't have to run two buttons and remember the sequence.
    async function cleanupKeywords(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // A PAUSED RUN IS CONTINUED, AND THE CONFIRM SAYS SO. The button used to start
      // from article 0 whatever was on disk -- a day of work discarded silently (field
      // report 2026-08-12). The backend now continues by default; this only makes the
      // click honest about which of the two is about to happen.
      let paused = null;
      try {
        const st0 = await api("/api/insights/reindex-job/status");
        if (st0 && (st0.state === "paused" || st0.state === "error") && (st0.articles_done || 0) > 0) paused = st0;
      } catch (_e) { /* status is a courtesy here; never block the action on it */ }
      const ask = paused
        ? t("Resume the keyword cleanup? It continues from where it stopped — {done} of {total} articles ({percent}%) are already re-indexed.")
            .replace("{done}", () => fmtNum(paused.articles_done || 0, 0))
            .replace("{total}", () => fmtNum(paused.articles_total || 0, 0))
            .replace("{percent}", () => String(paused.percent || 0))
        : t("Clean up keywords now? This re-indexes every article with the current engine, then removes the keywords left with no mentions. Heavy on a large corpus; keywords still in use and anything you curated are kept.");
      if (!confirm(ask)) return;
      if (btn) btn.disabled = true;
      const st = $("reindex-all-status");
      try {
        // ONE background job: re-index every article (KEYWORD-ONLY scope — this is a
        // keyword cleanup, ~2/3 less work than a full pass), then prune orphaned
        // keywords on completion — survives a tab close, resumes from its cursor.
        await _startReindexJob(true, "keywords");
        await _pollReindexJob(st, t);
      } catch (e) { _jobLineError(st, e); }
      finally { if (btn) btn.disabled = false; }
    }

    // THE KEYWORD FOLD (Q416 = a): re-key keywords written before lemmatisation, the way a
    // re-index would, without reading article text; then set each keyword's language from
    // its mentions (Q413/Q414). The status line is a PURE function of the job's status and
    // its report, so tests/keyword_fold_node_test.js drives it without a page. Every count
    // reads "Label: n" so no language has to agree a number with a noun.
    function _foldStatusText(s, report, t) {
      if (!s) return "";
      const n = (v) => fmtNum(Number(v || 0), 0);
      if (s.refusal === "lemmatisation-off") {
        return t("Lemmatisation is off in this install (OO_EXTRACT_LEMMA=0), so there is no base form to fold into.");
      }
      if (s.refusal === "no-lemmatiser") {
        return t("No lemmatiser is installed, so there is no base form to fold into.");
      }
      if (s.state === "error") {
        return t("The fold stopped on an error; the log has the details. Folding again continues from where it stopped.");
      }
      if (s.state === "done") {
        if (!report) return t("done");
        const f = report.fold || {};
        const lg = report.language || {};
        return t("Keywords folded: {folded} · mentions moved: {moved} · keywords whose language changed: {relanguaged}")
          .replace("{folded}", () => n(f.keywords_folded))
          .replace("{moved}", () => n((f.mentions_moved || 0) + (f.mentions_merged || 0)))
          .replace("{relanguaged}", () => n(lg.relanguaged));
      }
      const tal = s.tally || {};
      const bits = [];
      if (s.phase === "language") {
        bits.push(t("Setting each keyword's language from its mentions…"));
      } else if (s.keywords_total) {
        bits.push(t("Keywords checked: {done} of {total} ({percent}%)")
          .replace("{done}", () => n(s.keywords_done))
          .replace("{total}", () => n(s.keywords_total))
          .replace("{percent}", () => String(s.percent || 0)));
      }
      const moved = (tal.mentions_moved || 0) + (tal.mentions_merged || 0);
      if (moved) bits.push(t("Mentions moved: {moved}").replace("{moved}", () => n(moved)));
      if (s.parked_for_exclusive) bits.push(t("paused for an import"));
      else if (s.state === "paused") bits.push(t("paused"));
      return bits.join(" · ");
    }
    function _pollFoldJob(st, t) {
      return _watchJobLine("fold", "/api/insights/keyword-fold-job/status",
        "/api/insights/keyword-fold-job/report", _foldStatusText, st, t).settled;
    }
    async function foldKeywords(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const st = $("kw-fold-status");
      let s0 = null;
      try { s0 = await api("/api/insights/keyword-fold-job/status"); }
      catch (_e) { /* status is a courtesy here; never block the action on it */ }
      if (s0 && s0.refusal) { if (st) _drawJobLine("fold", st, _foldStatusText, s0, null, t); return; }
      // A PAUSED RUN IS CONTINUED, AND THE CONFIRM SAYS SO (the re-index job's lesson).
      const paused = s0 && (s0.state === "paused" || s0.state === "error");
      const ask = paused
        ? t("Continue folding keyword forms? It resumes where it stopped. Keywords already checked: {done} of {total}.")
            .replace("{done}", () => fmtNum(Number(s0.keywords_done || 0), 0))
            .replace("{total}", () => fmtNum(Number(s0.keywords_total || 0), 0))
        : t("Fold keyword forms now? Older keywords are filed under the base form new articles already use, so “studies” and “study” become one keyword. Phrases, names and keywords your families or groups use are left as they are. It runs in the background and can be paused from the task manager. A fold cannot be undone.");
      if (!confirm(ask)) return;
      if (btn) btn.disabled = true;
      try {
        try { await api("/api/insights/keyword-fold-job", { method: "POST" }); }
        catch (_e) { /* 409: one is already running; fall through and poll it */ }
        await _pollFoldJob(st, t);
      } finally { if (btn) btn.disabled = false; }
    }

    // THE SEARCH RE-INDEX (S04-07 S8; Q506 🔒 = b, Q507 = a): re-index the articles indexed
    // before Arabic folding and Chinese/Japanese word splitting. The status line is a PURE
    // function of the job's status and its report, so tests/search_reindex_node_test.js drives
    // it without a page. Every count reads "Label: n", so no language has to agree a number
    // with a noun, and an error is named by its CODE, never by exception text.
    function _searchReindexStatusText(s, report, t) {
      if (!s) return "";
      const n = (v) => fmtNum(Number(v || 0), 0);
      if (s.state === "error" && s.error === "index-not-upgraded") {
        return t("This store's search index has not been upgraded yet. Restart the app once, then run this again.");
      }
      if (s.state === "error") {
        return t("The search re-index stopped on an error; the log has the details. Running it again continues from where it stopped.");
      }
      if (s.state === "done") {
        if (!report) return t("done");
        const by = report.by_script || {};
        let line = t("Articles checked: {checked} · re-indexed: {reindexed} (Arabic: {arabic} · Chinese: {chinese} · Japanese: {japanese})")
          .replace("{checked}", () => n(report.articles_checked))
          .replace("{reindexed}", () => n(report.articles_reindexed))
          .replace("{arabic}", () => n(by.arabic))
          .replace("{chinese}", () => n(by.chinese))
          .replace("{japanese}", () => n(by.japanese));
        if (report.unsegmented_by_a_missing_segmenter) {
          line += " · " + t("Indexed without word splitting, their segmenter is no longer installed: {n}")
            .replace("{n}", () => n(report.unsegmented_by_a_missing_segmenter));
        }
        return line;
      }
      const tal = s.tally || {};
      const bits = [];
      if (s.articles_total) {
        bits.push(t("Articles checked: {done} of {total} ({percent}%)")
          .replace("{done}", () => n(s.articles_checked))
          .replace("{total}", () => n(s.articles_total))
          .replace("{percent}", () => String(s.percent || 0)));
      }
      if (tal.articles_reindexed) bits.push(t("Re-indexed: {n}").replace("{n}", () => n(tal.articles_reindexed)));
      if (s.parked_for_exclusive) bits.push(t("paused for an import"));
      else if (s.state === "paused") bits.push(t("paused"));
      return bits.join(" · ");
    }
    function _pollSearchReindex(st, t) {
      return _watchJobLine("fts", "/api/search/index-job/status", "/api/search/index-job/report",
        _searchReindexStatusText, st, t).settled;
    }
    async function reindexSearch(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const st = $("fts-reindex-status");
      let s0 = null;
      try { s0 = await api("/api/search/index-job/status"); }
      catch (_e) { /* status is a courtesy here; never block the action on it */ }
      // A PAUSED RUN IS CONTINUED, AND THE CONFIRM SAYS SO (the re-index job's lesson).
      const paused = s0 && (s0.state === "paused" || s0.state === "error");
      const ask = paused
        ? t("Continue the search re-index? It resumes where it stopped ({percent}% done).")
            .replace("{percent}", () => String(s0.percent || 0))
        : t("Re-index search for Arabic, Chinese and Japanese now? Articles whose search entry would change are indexed again; nothing else is touched. It runs in the background and can be paused from the task manager.");
      if (!confirm(ask)) return;
      if (btn) btn.disabled = true;
      try {
        try { await api("/api/search/index-job", { method: "POST" }); }
        catch (_e) { /* 409: one is already running; fall through and poll it */ }
        await _pollSearchReindex(st, t);
      } finally { if (btn) btn.disabled = false; }
    }

    // Keyword-growth (vocabulary) curve — cumulative distinct keywords vs cumulative
    // words added (maintainer ask 2026-06-24, at ~909k keywords). The SHAPE is the
    // diagnostic: a line that bows BELOW the dashed origin->end reference = the
    // vocabulary is saturating (healthy); hugging the reference = near-linear junk
    // growth (Heaps beta ~ 1). Data is fetched decrypt-free from the diagnostic
    // endpoint; rendered in the shared #chart-enlarge modal. Browser-unverified (fork-3).
    function _growthSvg(series, t) {
      if (!Array.isArray(series) || series.length < 2) {
        return `<div class="muted">${esc(t("Not enough data yet for a curve."))}</div>`;
      }
      const W = 820, H = 380, padL = 70, padR = 18, padT = 16, padB = 44;
      const xmax = Math.max(1, ...series.map((p) => p.tokens || 0));
      const ymax = Math.max(1, ...series.map((p) => p.keywords || 0));
      const X = (v) => padL + (v / xmax) * (W - padL - padR);
      const Y = (v) => H - padB - (v / ymax) * (H - padT - padB);
      const pts = series.map((p) => `${X(p.tokens || 0).toFixed(1)},${Y(p.keywords || 0).toFixed(1)}`).join(" ");
      const fmt = (n) => (n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : (n >= 1e3 ? Math.round(n / 1e3) + "k" : String(n)));
      const grid = [0, ymax / 2, ymax].map((v) =>
        `<line x1="${padL}" y1="${Y(v).toFixed(1)}" x2="${W - padR}" y2="${Y(v).toFixed(1)}" stroke="var(--border)" stroke-width="1"/>`
        + `<text x="${padL - 6}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--muted)">${esc(fmt(Math.round(v)))}</text>`).join("")
        + [0, xmax / 2, xmax].map((v) =>
          `<text x="${X(v).toFixed(1)}" y="${H - padB + 16}" text-anchor="middle" font-size="11" fill="var(--muted)">${esc(fmt(Math.round(v)))}</text>`).join("");
      return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(t("Cumulative keywords versus cumulative words"))}" style="width:100%;height:auto;background:var(--panel2);border:1px solid var(--border);border-radius:8px">`
        + grid
        + `<polyline points="${X(0).toFixed(1)},${Y(0).toFixed(1)} ${X(xmax).toFixed(1)},${Y(ymax).toFixed(1)}" fill="none" stroke="var(--muted)" stroke-width="1.5" stroke-dasharray="5 4"/>`
        + `<polyline points="${pts}" fill="none" stroke="var(--accent)" stroke-width="2.5"/>`
        + `<text x="${(W / 2).toFixed(0)}" y="${H - 6}" text-anchor="middle" font-size="12" fill="var(--fg)">${esc(t("Cumulative words added →"))}</text>`
        + `<text x="14" y="${(H / 2).toFixed(0)}" text-anchor="middle" font-size="12" fill="var(--fg)" transform="rotate(-90 14 ${(H / 2).toFixed(0)})">${esc(t("Cumulative keywords →"))}</text>`
        + `</svg>`
        + `<div class="hint muted" style="margin-top:4px">${esc(t("Dashed line = perfectly linear growth. The more the curve bows below it, the more the vocabulary is saturating (fewer junk keywords)."))}</div>`;
    }
    // Diagnostics: force the local corpus source-topic enrichment now (it also runs
    // automatically in the background). Zero-network; additive to Source.tags.
    // Q1124 = a (2026-09-15): the manipulation-pattern lens "flips on only when the
    // corpus is >= 100k articles and a labelled sample shows a false-positive rate
    // <= 5%; both numbers on the toggle." Both numbers are rendered here, and the
    // point of the surface is that it says which of the two is MEASURED.
    //
    // The corpus size is a count this app owns. The false-positive rate is not: it
    // needs a person judging a sample of flagged pairs, so the server OMITS the
    // field rather than defaulting it, and this reads the omission as "unmeasured"
    // rather than as 0 -- `!= null` and not a truthiness test, because 0.0 is a
    // legal rate and would be a different, much stronger claim.
    // The last payload, kept so a language switch can REPAINT without fetching. The
    // panel is built at render time from t() calls, so the i18n DOM walker cannot
    // reach the composed lines -- the frozen-locale class -- and a re-fetch on every
    // switch would be work nobody asked for.
    let _patternsGate = null;

    function _renderPatternsGate() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("patterns-gate"), state = $("patterns-gate-state");
      if (!box || !_patternsGate) return;
      const g = _patternsGate;
      const num = (typeof fmtNum === "function") ? fmtNum : (x => String(x));
      // Each LABEL is its own element. The walker matches a text node EXACTLY, so a
      // label welded to its value ("Corpus size: 24 / 100000") is not a key and can
      // never be translated -- measured in the Chromium walk, where this line stayed
      // English in fr while the pills beside it translated.
      // The separator is the READER's, through the one keyed "{prefix}: {text}" frame
      // (re-walk U-7): a hard-coded ": " printed "Taille du corpus: 453" in fr and
      // "语料库规模: 453" in zh, where the At-rest panel beside it wrote "Corpus : …".
      const corpus = ooLabelHtml(`<span>${esc(t("Corpus size"))}</span>`,
        `<b>${num(g.corpus_articles)}</b> / ${num(g.corpus_bar)}`)
        + ` <span class="pill ${g.corpus_met ? "ok" : "warn"}">${esc(g.corpus_met ? t("met") : t("not met"))}</span>`;
      // ABSENT, never zero -- `!= null`, because 0.0 is a legal rate and a much
      // stronger claim than "we have not measured it".
      const fpLabel = `<span>${esc(t("False-positive rate"))}</span>`;
      const fp = g.false_positive_rate != null
        ? ooLabelHtml(fpLabel, `<b>${ooLtrIsolate((100 * g.false_positive_rate).toFixed(1) + "%")}</b> / ${ooLtrIsolate((100 * g.false_positive_bar).toFixed(0) + "%")}`)
        : ooLabelHtml(fpLabel, `<span class="pill warn">${esc(t("unmeasured"))}</span>`)
          + ` <span class="muted">${esc(t("needs a labelled sample judged by a person"))}</span>`;
      box.innerHTML = `<div>${corpus}</div><div>${fp}</div>`
        + `<div class="card-caveat">${esc(t(g.caveat || ""))}</div>`;
      if (state) state.textContent = g.can_flip ? "" : t("off — the gate is not met");
      const cb = $("patterns-lens");
      if (cb) { cb.checked = !!g.can_flip; cb.disabled = !g.can_flip; }
    }

    // Q1124 = a (2026-09-15): the manipulation-pattern lens "flips on only when the
    // corpus is >= 100k articles and a labelled sample shows a false-positive rate
    // <= 5%; both numbers on the toggle." Both are rendered, and the point of the
    // surface is that it says which of the two is MEASURED: the corpus size is a
    // count this app owns, the false-positive rate needs a person judging a sample
    // of flagged pairs, so the server OMITS that field rather than defaulting it.
    async function loadPatternsGate() {
      const box = $("patterns-gate"), state = $("patterns-gate-state");
      if (!box) return;
      try {
        _patternsGate = await api("/api/signals/patterns-gate");
        _renderPatternsGate();
      } catch (e) {
        _patternsGate = null;
        box.innerHTML = "";
        if (state) state.textContent = _failMsg("Could not read the Patterns gate: {error}", e);
      }
    }

    async function enrichSources(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      // Row 361: the button's lines follow a language switch (ooLive); the release puts its own label back.
      btn.disabled = true;
      ooLive(btn, () => t("Enriching…"));
      try {
        const d = await api("/api/diagnostics/enrich-sources", { method: "POST" });
        const n = d.sources_updated || 0, tags = d.tags_added || 0;
        ooLive(btn, () => tf("Sources enriched: {n} · tags added: {tags}", { n, tags }));
      } catch (e) {
        ooLive(btn, () => t("Enrich failed — see console"));
        console.error("enrichSources", e);
      }
      setTimeout(() => { ooLive(btn, null); btn.disabled = false; }, 4000);
    }

    // Diagnostics: the NETWORKED source_type pass (Wikidata). Gated by the one
    // network consent (invariant #14); the backend also refuses under airplane mode.
    async function enrichSourceTypes(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Fill source types from Wikidata (egresses to Wikidata over your transport)"))) return;
      btn.disabled = true;
      ooLive(btn, () => t("Enriching in the background…"));
      try {
        // Runs ~8 min in a background job (returns {mode, started, job}); poll the job
        // to completion for the REAL tally instead of the empty start-state ("Typed 0
        // of 0 scanned" the instant it began).
        await api("/api/diagnostics/enrich-source-types", { method: "POST" });
        const st = await pollJobStatus("/api/diagnostics/enrich-source-types/status");
        if (st.state === "error") {
          ooLive(btn, () => t("Enrich failed — see console"));
          console.error("enrichSourceTypes", st.error);
        } else if (_jobStillRunning(st)) {
          // Stopped watching, not finished — never show the start-state's "0/0".
          ooLive(btn, () => t("Still running in the background — see the task manager."));
        } else {
          const res = st.result || {};
          ooLive(btn, () => t("Typed source types:") + " " + (res.sources_typed || 0) + "/" + (res.scanned || 0)
            // A source whose lookup Wikidata redirected off its own host is counted, not followed: say so beside the tally.
            + (res.sources_refused ? " · " + res.sources_refused + " " + t("refused") : ""));
        }
      } catch (e) {
        ooLive(btn, () => t("Enrich failed — see console"));
        console.error("enrichSourceTypes", e);
      }
      setTimeout(() => { ooLive(btn, null); btn.disabled = false; }, 6000);
    }

    // Session forensics (E2, #596): surface the app's own root-cause records so a crash /
    // slow unlock / mystery disk-bloat answers itself. Read-only GET; the backend method
    // strings (the OOM INFERENCE wording, the inventory method) are shown VERBATIM — they
    // are caveats, kept visible, never re-worded. No delete affordance this round.
    function _fmtTs(s) {
      return s ? String(s).replace("T", " ").replace(/(\+00:00|Z)$/, " UTC") : "—";
    }
    // Row 284: the data-folder total line of the forensics panel. A folder it could not list has no totals at
    // all ("not measured", never 0 B); refused folders or files make every figure a lower bound ("at least",
    // with the reason on screen).
    function _invTotalHtml(inv, t) {
      const tot = inv.totals || {};
      // A folder that does not exist yet (fresh install) holds 0 bytes for real; only a refused listing is "not measured".
      if (inv.unreadable)
        return '<div class="muted">' + ooLabelHtml(esc(t("Total on disk")),
               '<span style="color:var(--caveat)">' + esc(t("not measured")) + "</span>") + "</div>";
      const low = tot.unread_entries ? esc(t("at least")) + " " : "";
      return '<div class="muted">' + ooLabelHtml(esc(t("Total on disk")), low + esc(humanBytes(tot.total_bytes || 0)) +
             " (" + esc(t("database")) + " " + low + esc(humanBytes(tot.db_bytes || 0)) +
             " · WAL " + low + esc(humanBytes(tot.wal_bytes || 0)) +
             " · " + esc(t("other")) + " " + low + esc(humanBytes(tot.other_bytes || 0)) + ")") + "</div>" +
             (tot.unread_entries ? '<div class="card-caveat">' +
               esc(t("Some folders or files here could not be read; this figure counts only the ones that could.")) + "</div>" : "");
    }
    function _renderSessionForensics(d, t) {
      const parts = [];
      // 1) Previous-session verdict (the honest OOM inference).
      const prev = d.previous_session || {};
      const v = prev.previous_session;
      let badge;
      if (v === "clean") badge = '<span class="pill ok">' + esc(t("Ended cleanly")) + "</span>";
      else if (v === "unclean-end") badge = '<span class="pill warn">' + esc(t("Ended unexpectedly")) + "</span>";
      else badge = '<span class="pill">' + esc(String(v || "—")) + "</span>";
      let ph = "<div><b>" + esc(t("Previous session")) + "</b> " + badge + "</div>";
      if (prev.started_at || prev.ended_at)
        ph += '<div class="muted">' + esc(t("Started")) + " " + esc(_fmtTs(prev.started_at)) +
              " · " + esc(t("Ended")) + " " + esc(_fmtTs(prev.ended_at)) + "</div>";
      const smp = prev.last_collector_sample;
      // Sizes through the one localised writer (Y9), from bytes: the collector samples
      // MiB (psutil / 1024**2), the binary step `_sizeText` divides by. "RSS" is the
      // measure's own name (resident set size) and stays as it is; the "available" half is
      // a keyed frame, so a locale decides where its word goes.
      const _mib = (v) => _fmtBytes(Number(v) * 1048576);
      const _tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (smp)
        ph += '<div class="muted">' + ooLabelHtml(esc(t("Last recorded memory")),
              (smp.rss_mb != null ? esc(_mib(smp.rss_mb)) + " RSS" : "—") +
              (smp.mem_avail_mb != null ? " · " + esc(_tf("{size} available", { size: _mib(smp.mem_avail_mb) })) : "")) + "</div>";
      if (prev.method) ph += '<div class="card-caveat">' + ooSaidHtml(prev, "method") + "</div>";  // verbatim inference
      if (prev.note) ph += '<div class="muted">' + ooSaidHtml(prev, "note") + "</div>";
      parts.push('<div style="margin-top:6px">' + ph + "</div>");

      // 2) Last unlock timing (why unlock was slow — one-time migrations / index / WAL recovery).
      const u = d.last_unlock || prev.last_unlock;
      if (u) {
        let uh = "<div><b>" + esc(t("Last unlock")) + "</b> ";
        // The seconds through the shared "{n} s" frame, isolated (R14): "1.2 s" read
        // "s 1.2" on an Arabic page.
        if (u.synchronous_total_ms != null) uh += esc(_diagIso(_tf("{n} s", { n: fmtNum(u.synchronous_total_ms / 1000, 1) })));
        uh += "</div>";
        if (u.wal_bytes_before_open != null)
          uh += '<div class="muted">' + ooLabelHtml(esc(t("WAL before first open")), esc(humanBytes(u.wal_bytes_before_open))) + "</div>";
        if (Array.isArray(u.phases) && u.phases.length)
          uh += '<div class="muted">' + ooLabelHtml(esc(t("phases")),
                u.phases.map((p) => esc(p.phase) + " (" + esc(_diagIso(_tf("{n} ms", { n: fmtNum(Math.round(p.ms), 0) }))) + ")").join(" · ")) + "</div>";
        if (u.method) uh += '<div class="card-caveat">' + ooSaidHtml(u, "method") + "</div>";  // verbatim method
        parts.push('<div style="margin-top:8px">' + uh + "</div>");
      }

      // 3) Data-dir inventory (what fills the disk; orphaned PLAINTEXT staging flagged loudly).
      const inv = d.inventory || {};
      const tot = inv.totals || {};
      let ih = "<div><b>" + esc(t("Data folder")) + '</b> <span class="muted">' + esc(inv.data_dir || "") + "</span></div>";
      ih += _invTotalHtml(inv, t);  // row 284: "not measured" / "at least", never a 0 it did not read
      const stg = inv.suspect_staging || [];
      if (stg.length) {
        let sh = '<div class="note warn" style="margin-top:6px"><b>' + esc(t("Orphaned staging detected")) + "</b> " +
                 esc(humanBytes(tot.orphaned_staging_bytes || 0)) + '<ul style="margin:4px 0 0 16px">';
        stg.forEach((s) => {
          sh += "<li>" + esc(s.name) + " — " + esc(humanBytes(s.bytes || 0));
          if (s.plaintext_snapshot) sh += " <b>" + esc(t("Decrypted copy on disk — remove it deliberately.")) + "</b>";
          sh += "</li>";
        });
        ih += sh + "</ul></div>";
      }
      // Row 790 b: staging a running backup/restore job of this process holds is listed apart, as in use (never as orphaned,
      // and without the remove-it line: it is not to be removed while its job runs). Existing labels only.
      const live = inv.live_staging || [];
      if (live.length) {
        let lh = '<div class="muted" style="margin-top:6px"><b>' + esc(t("Backup/restore staging")) + '</b> <span class="pill">' +
                 esc(t("in use")) + "</span> " + esc(humanBytes(tot.live_staging_bytes || 0)) + '<ul style="margin:4px 0 0 16px">';
        live.forEach((s) => { lh += "<li>" + esc(s.name) + " — " + esc(humanBytes(s.bytes || 0)) + "</li>"; });
        ih += lh + "</ul></div>";
      }
      const ent = (inv.entries || []).slice(0, 12);
      if (ent.length)
        ih += '<div class="muted" style="margin-top:4px">' +
              ent.map((e) => esc(e.name) + ' <span class="pill">' + esc(e.kind) + "</span> " +
                (e.unread_entries ? esc(t("at least")) + " " : "") + esc(humanBytes(e.bytes || 0)) +
                (e.files ? " · " + esc(e.files === 1 ? _tf("{n} file", { n: fmtNum(1, 0) })
                  : _tf("{n} files", { n: fmtNum(e.files, 0) })) : "")).join("<br>") + "</div>";
      if (inv.method) ih += '<div class="card-caveat">' + ooSaidHtml(inv, "method") + "</div>";  // verbatim method
      if (inv.note) ih += '<div class="muted">' + ooSaidHtml(inv, "note") + "</div>";
      parts.push('<div style="margin-top:8px">' + ih + "</div>");

      return parts.join("");
    }
    async function loadSessionForensics(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("session-forensics-out");
      if (!out) return;
      if (btn) btn.disabled = true;
      // Row 361: drawn through ooLiveHtml, so a language switch redraws the report from this reading.
      ooLiveHtml(out, () => '<div class="muted">' + esc(t("Loading…")) + "</div>");
      try {
        const d = await api("/api/diagnostics/session-forensics");
        ooLiveHtml(out, () => _renderSessionForensics(d, t));
      } catch (e) {
        ooLiveHtml(out, () => '<div class="note err">' + esc(t("Could not load session forensics.")) + " " + esc(e.message) + "</div>");
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // The store's country form and what a migration would rewrite (row B1). Read-only: the migration is a command run
    // with the app closed, so this shows the instruction and the estimate and starts nothing.
    let _countryFormTicket = 0;
    function _renderCountryForm(d, t) {
      if (!d.readable) return '<div class="note err">' + esc(t("The form of this store could not be read, so nothing was assumed.")) + "</div>";
      const lines = [];
      lines.push(`<div>${esc(t("This store keeps country codes as"))} <b>${d.form === "alpha3" ? "ISO 3166-1 alpha-3 (FRA)" : "ISO 3166-1 alpha-2 (fr)"}</b>.</div>`);
      if (d.form === "alpha2") {
        lines.push(`<div class="hint">${esc(t("This is how every store made before 0.5 is kept. The app reads and writes it as it always did; nothing is wrong. To move it to alpha-3, close the app and run:"))} <code>${esc(d.command)}</code></div>`);
      }
      if (d.estimate) {
        const e = d.estimate;
        if (e.refused) lines.push(`<div class="note err">${esc(e.refused)}</div>`);
        else {
          lines.push(`<div>${ooLabelHtml(esc(t("Rows a migration would rewrite")), `<b>${fmtNum(Number(e.rows_to_rewrite || 0), 0)}</b>`)}</div>`);
          const left = Object.entries(e.left_as_stored || {});
          if (left.length) lines.push(`<div class="hint">${ooLabelHtml(esc(t("Left exactly as stored, because they have no ISO meaning")), left.map(([k, v]) => esc(k) + " " + esc(Object.entries(v).map(([a, n]) => a + " ×" + n).join(", "))).join("; "))}</div>`);
          lines.push(`<div class="hint">${esc(e.time || "")}</div>`);
        }
      }
      const j = d.journal;
      if (j) lines.push(`<div class="hint">${ooLabelHtml(esc(t("Last migration")), esc(j.state || "") + (j.backup ? " · " + esc(t("safety copy")) + " " + esc(j.backup) : ""))}</div>`);
      return lines.join("");
    }
    async function loadCountryForm(btn, withEstimate) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("country-form-out");
      if (!out) return;
      const me = ++_countryFormTicket;
      if (btn) btn.disabled = true;
      // Row 361: drawn through ooLiveHtml, so a language switch redraws the form from this reading.
      ooLiveHtml(out, () => '<div class="muted">' + esc(t("Loading…")) + "</div>");
      try {
        const d = await api("/api/diagnostics/country-form" + (withEstimate ? "?estimate=true" : ""));
        if (me !== _countryFormTicket) return;
        ooLiveHtml(out, () => _renderCountryForm(d, t));
      } catch (e) {
        if (me !== _countryFormTicket) return;
        ooLiveHtml(out, () => '<div class="note err">' + esc(t("Could not read the country form.")) + " " + esc(e.message) + "</div>");
      } finally {
        if (btn && me === _countryFormTicket) btn.disabled = false;
      }
    }

    // Diagnostics: DISCOVER new sources from Wikidata for chosen countries and add
    // them DISABLED for review (never scraped until enabled). Networked -> consent-gated.
    async function discoverSources(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const cc = (document.getElementById("discover-cc").value || "").trim();
      if (!cc) { toast(t("Enter country codes first, e.g. ke,ng,br"), "err"); return; }
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Discover sources from Wikidata (egresses to Wikidata over your transport)"))) return;
      btn.disabled = true;
      ooLive(btn, () => t("Discovering…"));
      try {
        const d = await api("/api/diagnostics/discover-sources?countries=" + encodeURIComponent(cc), { method: "POST" });
        const n = d.added || 0;
        ooLive(btn, () => tf("Disabled sources added: {n}. Review them in Settings → Sources.", { n }));
      } catch (e) {
        ooLive(btn, () => t("Discovery failed — see console"));
        console.error("discoverSources", e);
      }
      setTimeout(() => { ooLive(btn, null); btn.disabled = false; }, 6000);
    }

    // WORLD discovery (maintainer-asked 2026-07-15): the same Wikidata discovery over
    // EVERY country, as a background, cancellable, RESUMABLE job (persisted per-country
    // cursor — a cancel / airplane pause / restart continues where it stopped). Every
    // insert stays a DISABLED source for review. Networked -> the one consent popup;
    // cancel lives in the task manager (kind "discover-world-sources").
    async function discoverWorld(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const out = document.getElementById("discover-world-status");
      // Row 361: the status line and the button follow a language switch (ooLive); every line is a render.
      const say = (render) => { if (out) ooLive(out, render); };
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Discover sources worldwide from Wikidata — a long background job over every country (egresses to Wikidata over your transport)"))) return;
      btn.disabled = true;
      ooLive(btn, () => t("Discovering worldwide…"));
      try {
        const d = await api("/api/diagnostics/discover-world", { method: "POST" });
        if (d && d.started === false && d.job && d.job.state === "running") {
          say(() => t("Already running — see the task manager."));
        }
        // Long job: poll with a live status line; give up WATCHING (not the job) after
        // 30 min — it keeps running server-side and stays visible in the task manager.
        const st = await pollJobStatus("/api/diagnostics/discover-world/status", {
          intervalMs: 4000,
          onProgress: (s) => {
            if (!s) return;
            const p = s.progress ? ` ${s.done}/${s.total}` : "";
            const detail = s.detail;   // the server's own words, shown as sent
            say(() => (detail || t("Working…")) + p);
          },
        });
        if (st && st.state === "error") {
          say(() => t("World discovery failed — see console"));
          console.error("discoverWorld", st.error);
        } else if (_jobStillRunning(st)) {
          say(() => t("Still running in the background — see the task manager."));
        } else if (st && st.result) {
          const r = st.result;
          if (out) ooLiveHtml(out, () => esc(tf("Countries done: {done}/{requested} · new disabled sources: {added} · disabled sources added in total: {total}",
            { done: r.countries_done, requested: r.countries_requested, added: r.added_this_run, total: r.added_total }))
            + (r.paused_reason ? " — " + ooSaidHtml(r, "paused_reason") : ""));
        }
      } catch (e) {
        say(() => t("World discovery failed — see console"));
        console.error("discoverWorld", e);
      }
      ooLive(btn, null);
      btn.disabled = false;
    }

    async function viewKeywordGrowth(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (btn) btn.disabled = true;
      try {
        const d = await api("/api/diagnostics/keyword-growth");
        const dlg = $("chart-enlarge"); if (!dlg) { toast(t("Could not open the chart.")); return; }
        // Row 361: the title, the caveat and the body draw through ooLive/ooLiveHtml, so a language switch with the
        // dialog open redraws them from this reading. The dialog is SHARED (chartEnlarge writes it directly and leaves
        // its title to the i18n walker), so the three nodes are released when it closes.
        const ids = ["chart-enlarge-title", "chart-enlarge-note", "chart-enlarge-body"];
        ooLive($(ids[0]), () => t("Keyword-growth curve"));
        const note = $(ids[1]);
        if (note) { ooLive(note, () => ooSaidText(d, "caveat")); note.style.display = d.caveat ? "" : "none"; }
        const body = $(ids[2]); if (!body) return;
        ooLiveHtml(body, () => _keywordGrowthHtml(d, t));
        dlg.addEventListener("close", () => { ids.forEach((id) => ooLive($(id), null)); }, { once: true });
        if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
      } catch (e) {
        toast(t("Could not load the keyword-growth curve."));
      } finally { if (btn) btn.disabled = false; }
    }
    function _keywordGrowthHtml(d, t) {
      const tot = d.totals || {}, heaps = d.heaps || {}, rate = d.minting_rate_per_1000_words || {};
      // Each "Label: n" through the ONE keyed separator frame (W18; B14's Z3), and each
      // count through fmtNum, not the browser's locale.
      const head = ooLabelHtml(esc(t("Keywords")), `<b>${fmtNum(tot.keywords || 0, 0)}</b>`) + " · "
        + ooLabelHtml(esc(t("words")), `<b>${fmtNum(tot.tokens || 0, 0)}</b>`)
        + (heaps.beta != null ? ` · Heaps β = <b>${esc(String(heaps.beta))}</b>` : "")
        + (rate.start != null && rate.end != null
            ? " · " + ooLabelHtml(esc(t("new keywords / 1,000 words")),
              `<b>${esc(String(rate.start))} → ${esc(String(rate.end))}</b>`) : "");
      return `<div class="hint" style="margin-bottom:6px">${head}</div>` + _growthSvg(d.series, t);
    }

    // All-diagnostics archive as a BACKGROUND job (D2, field-test Item 10): the old button
    // did a SYNCHRONOUS /api/diagnostics/all build that froze the single-worker server for
    // minutes on a large corpus. This starts the background job, polls its status, shows live
    // progress, and downloads when ready. JOB-STATE-AS-TRUTH: a dropped poll shows an honest
    // "connection hiccup — retrying", NEVER "failed" — only a backend error state says failed.
    //
    // THE CEILING IS A DISPLAY BOUND, NOT A BOUND ON THE BUILD, so outliving it must SAY so.
    // The old loop ran a fixed 1800 iterations and, on exhaustion, simply fell out: no
    // message, the status frozen on its last "Building in the background… N%" line, the
    // button re-enabled. That is indistinguishable from a crash, and it is what a field
    // report described as "takes forever and then seems to stop" — the build had in fact
    // finished, unclaimed, after the watcher had stopped looking. 60 minutes is also
    // structurally too short now: the bundle carries ~55 members and each is allowed
    // OO_ALL_DIAG_{DB,NONDB}_MEMBER_DEADLINE_S (300 s default), so a corpus-scale run is
    // permitted hours and routinely takes them. Any exit without a terminal job state now
    // reports one, and the advice is true at that moment: the job is still registered and
    // RUNNING, so /api/jobs lists it and the task manager shows its live progress.
    const _ALL_DIAG_POLL_CEILING_MS = 6 * 60 * 60 * 1000;
    // NUMBERED FILE SETS, FIVE TO A CLICK (maintainer-asked 2026-10-01: «cap the size of each zip
    // to 1MB (same for diagnostics), by splitting and numbering the files adequately»).
    //
    // WHY THESE NUMBERS. The maintainer's uploads take FIVE files per message and fail from about
    // 1.2 MB a file, so every set is files of at most 1,000,000 bytes (the server's
    // UPLOAD_PART_BYTES), each opening on its own, and the page saves them five to a click: a
    // click is what makes a browser treat a download as user-started (the build that produced the
    // set was asynchronous and had already spent the click that started it), and five is what one
    // message takes. The set can be hundreds of files, so there is deliberately NO background
    // loop of hundreds: "Save all the rest" is one explicit click for a person who wants it.
    // The MANIFEST is saved first (it names every file with its size and SHA-256), and the button
    // beside the part-number box saves five files from that part on, e.g. after a few files failed
    // to upload. The page only ASKS THE BROWSER to save: it cannot see a refused multiple-download
    // prompt or a file the browser failed to fetch, so no message says a file "was saved".
    const _PARTS_PER_CLICK = 5;
    // {files, base, kind, single, pos, mcount, pcount, shown, saving, offered}: the set the bar is offering. `single`
    // is true for the archive handed over as ONE file (R119: an archive that fits one file is not split), the
    // one case the wording says "the file", not "N files". `pos`
    // is where the next click starts: the furthest file any click has reached, so sending part 3 again
    // after twenty files never sends "Save the next 5" back over files already saved; `shown` the number the page itself last wrote in the box (a
    // different value in the box is the person's own), `saving` is true while one click's files are
    // being handed over (a second click then does nothing), `kind` is "keywords" or "diagnostics" (a
    // part number typed for one is never applied to the other), `offered` holds the indexes of the
    // files the browser was asked for, so a part sent again is not counted twice.
    let _partsSet = null;
    // Every action that replaces the bar's set takes a number; one that finds a newer number after
    // an await was overtaken and leaves the bar to the newer one.
    let _partsGen = 0;
    // The generation of the NEWEST keyword or diagnostics-split request that has not finished, 0 when
    // none has: the finished diagnostics build must know whether the newest press has not landed yet
    // (an older one that a newer press overtook is dropped when it lands, so it never counts). A press
    // that saves ("again") finishes when its save ends, not when its answer lands, so a press that has
    // already landed is told apart by the bar holding its set, not by this number.
    let _partsBusy = 0;

    // The manifest first, then the numbered parts in order (the listing carries both kinds).
    function _partsFiles(listing) {
      const all = (listing && listing.files) || [];
      return all.filter((f) => f.kind === "manifest").concat(all.filter((f) => f.kind !== "manifest"));
    }

    // What the next click saves: files [from, to) of the set, `count` of them, clamped.
    function _partsWindow(total, pos, count) {
      const from = Math.max(0, Math.min(pos, total));
      return {from, to: Math.min(total, from + Math.max(0, count))};
    }

    // The label of the Save button: what ONE click will do from here.
    function _partsNextLabel(total, pos, single) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const n = Math.min(_PARTS_PER_CLICK, total - pos);
      if (single) return t("Save the Diagnostics file");
      if (pos === 0 && total <= _PARTS_PER_CLICK) return tf("Save all {n} files", {n});
      if (pos === 0) return tf("Save the first {n}", {n});
      if (total - pos === 1) return t("Save the last file");
      if (total - pos <= _PARTS_PER_CLICK) return tf("Save the last {n}", {n});
      return tf("Save the next {n}", {n});
    }

    // Row 361: every line of the parts bar is a RENDER, so it follows a language switch (ooLive); the current one is
    // kept so a later line can extend it (the hand-over in runAllDiagnostics).
    let _partsStatusRender = null;
    function _partsStatus(render) {
      const bar = $("parts-bar"), el = $("parts-status");
      if (bar) bar.hidden = false;
      _partsStatusRender = render;
      if (el) ooLive(el, render);
    }

    function _partsRender() {
      const set = _partsSet;
      const next = $("parts-next"), rest = $("parts-rest"), from = $("parts-from");
      const box = $("parts-from-wrap"), go = $("parts-from-go");
      const left = set ? set.files.length - set.pos : 0;
      const busy = !!(set && set.saving);
      const fromShown = !!set && set.pcount >= 2;
      if (next) {
        next.hidden = left <= 0;
        next.disabled = busy;
        if (set) next.textContent = _partsNextLabel(set.files.length, set.pos, set.single);
      }
      if (rest) { rest.hidden = left <= _PARTS_PER_CLICK; rest.disabled = busy; }
      if (box) box.hidden = !fromShown;
      if (go) { go.hidden = !fromShown; go.disabled = busy; }
      if (from && set) {
        // the next part to save, never past the last one: after a full save the box then offers
        // the last part, a number that can be sent again, not "13 of 12"
        from.value = String(Math.min(set.pcount, Math.max(1, set.pos - set.mcount + 1)));
        from.max = String(set.pcount);
        set.shown = from.value;
      }
    }

    function _partsOffer(listing, kind) {
      const files = _partsFiles(listing);
      const pcount = files.filter((f) => f.kind !== "manifest").length;
      const single = !!(listing && listing.single_file) && files.length === 1 && files[0].kind === "archive";
      _partsSet = {files, base: listing.download_base, kind, single, pos: 0, mcount: files.length - pcount, pcount,
                   shown: "", saving: false, offered: new Set()};
      _partsRender();
      return _partsSet;
    }

    // The part number the person typed in the box for a set of this `kind`; 0 when they left what
    // the page wrote there (or the bar holds the other kind of set).
    function _partsTyped(kind) {
      const set = _partsSet, typed = $("parts-from");
      if (!set || !typed || set.kind !== kind || typed.value === set.shown) return 0;
      const want = parseInt(typed.value, 10);
      return isFinite(want) && want >= 1 ? want : 0;
    }

    // Hand `count` files to the browser, from where the last click stopped, or from part
    // `fromPart` (1 = the first numbered part; the manifest is never saved again that way).
    async function _partsSave(count, fromPart) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const set = _partsSet;
      if (!set || set.saving) return;   // a second click while files are on their way does nothing
      let note = () => "";   // a render, like the line it prefixes
      let start = set.pos;   // a typed part number is a side trip: it never moves `pos` back
      if (fromPart != null) {
        if (!isFinite(fromPart) || fromPart < 1) {
          _partsStatus(() => tf("Type a part number from 1 to {n}.", {n: set.pcount}));
          return;
        }
        const first = Math.min(fromPart, set.pcount);
        if (first < fromPart) {
          note = () => tf("There are only {n} parts, so saving starts at the last part.", {n: set.pcount}) + " ";
        }
        start = set.mcount + first - 1;
      }
      const win = _partsWindow(set.files.length, start, count);
      set.saving = true;
      _partsRender();
      let fresh = 0;   // files of this click the browser was not asked for before
      try {
        for (let i = win.from; i < win.to; i++) {
          if (_partsSet !== set) return;   // another set took the bar: this one is not ours to finish
          const f = set.files[i];
          const a = document.createElement("a");
          a.href = set.base + encodeURIComponent(f.name);
          a.download = f.name;
          a.hidden = true;
          document.body.appendChild(a);
          a.click();
          a.remove();
          if (!set.offered.has(i)) fresh++;
          set.offered.add(i);
          // Staggered: a browser drops concurrent downloads opened in one tick, and a silently
          // missing file is exactly the incomplete set this exists to avoid handing someone.
          await new Promise((r) => setTimeout(r, 400));
        }
      } finally {
        set.saving = false;
        if (_partsSet === set) set.pos = Math.max(set.pos, win.to);
      }
      if (_partsSet !== set) return;   // never write the status of a set that is no longer shown
      _partsRender();
      const done = set.offered.size;
      if (set.single) {
        // one file: «those files» and «all N files» would say what was not asked. A second press of the
        // «again» link offers the file as a new set, so it reads the same as the first: asked, not saved.
        _partsStatus(() => t("Asked your browser to save the Diagnostics file. Check that it arrived, then send it."));
      } else if (fresh === 0 && win.to > win.from) {
        // a resend changes no count, so the line says what the click did
        _partsStatus(() => note() + t("Asked your browser to save those files again."));
      } else if (done >= set.files.length) {
        _partsStatus(() => note() + tf("Asked your browser to save all {n} files. Check that they all arrived, then send them together: the manifest lists every file with its size and checksum.",
                               {n: set.files.length}));
      } else {
        _partsStatus(() => note() + tf("Asked your browser to save {done} of {n} files.", {done, n: set.files.length}));
      }
    }

    function partsSaveNext() { return _partsSave(_PARTS_PER_CLICK); }
    function partsSaveRest() { return _partsSave(_partsSet ? _partsSet.files.length : 0); }
    function partsSaveFrom() {
      const typed = $("parts-from");
      return _partsSave(_PARTS_PER_CLICK, typed ? parseInt(typed.value, 10) : NaN);
    }

    // The set is ready: say how many files, and wait for the click that saves the first five. The size
    // named is the one the SERVER cut to (its listing says so), never a number written here: the cap is
    // the upload channel's and one constant on the server moves it.
    function _partsReady(listing, kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const set = _partsOffer(listing, kind);
      if (set.single) {
        const size = (typeof _fmtBytes === "function") ? _fmtBytes(set.files[0].bytes) : String(set.files[0].bytes);
        _partsStatus(() => tf("The Diagnostics file is ready ({size}).", {size}));
        return set;
      }
      const cap = Number((listing && (listing.part_max_bytes || listing.volume_max_bytes)) || 0);
      // A cap under 1 MB (an operator's OO_DIAG_VOLUME_MAX_MB below 1) reads «0.02», never «0 MB each».
      const mb = cap >= 1e6 ? String(Math.round(cap / 1e6)) : (cap > 0 ? String(Math.round(cap / 1e4) / 100) : "0.2");
      _partsStatus(() => tf("{n} files of at most {mb} MB each are ready (manifest: {m}, numbered parts: {parts}).",
                      {n: set.files.length, mb, m: set.mcount, parts: set.pcount})
        + " " + t("Your browser may ask once to allow several downloads: allow them."));
      return set;
    }

    // WHERE THE ANSWER LANDS (field report 2026-10-06: «running the full diagnostics did not work, I had
    // to push the "again" button»). A build took nine to forty-eight minutes on the machines that
    // reported (the manifests of the ten bundles), and when it ended the line beside the button was
    // blanked while the Save button sat 300-500 px lower than the button that was pressed, under every
    // unrelated button of the panel: measured in Chromium at 1280x720 and 1024x640, the button was off
    // the screen or on its last pixels. That fits a person who saw the progress end in silence and
    // pressed the one button that does save at once ("again"); no bundle records a window size or why
    // Save was not pressed, so it is the likely sequence and not a witnessed one. So the bar now sits
    // directly under the buttons that fill it (index.html), and this brings it into view when the
    // person is still looking at the button they pressed. It does NOT move a page whose reader has gone
    // elsewhere: a page that scrolls by itself is worse than a button to find. `near` is the pressed
    // button.
    function _partsShow(near) {
      const bar = $("parts-bar");
      if (!bar || bar.hidden || !near || typeof near.getBoundingClientRect !== "function") return;
      const r = near.getBoundingClientRect();
      const vh = window.innerHeight || (document.documentElement && document.documentElement.clientHeight) || 0;
      if (!vh || r.bottom < 0 || r.top > vh) return;   // the pressed button is off the screen: the person is elsewhere
      if (typeof bar.scrollIntoView === "function") bar.scrollIntoView({block: "nearest"});
    }

    // The keyword log as numbered files. mode: "all" (every keyword, no total cap: the one that has a
    // control, the "All keywords" link), "default" (top 5,000 per language, aims under 9 MB in all) or
    // "again" (the newest set still on this machine, saved again without rebuilding it, starting at the
    // typed part number). R123 (29b) took the other two keyword buttons out (the top-5,000 log and the one
    // that saved the last set again): the Diagnostics archive carries the keyword digest where the build ran it (every
    // summary, the top 100 keywords) and this link is the per-keyword list. Their routes stay, and so do these two
    // modes (tests/parts_delivery_node_test.js).
    async function downloadKeywordParts(btn, mode) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const urls = {
        "default": "/api/diagnostics/keywords?format=parts",
        "all": "/api/diagnostics/keywords?format=parts&per_lang=1000000000&max_mb=0",
        "again": "/api/diagnostics/keywords/parts/latest",
      };
      if (!urls[mode]) return;
      const gen = ++_partsGen;
      // "again" starts at the part number the person typed (read BEFORE the bar is cleared)
      const startAt = mode === "again" ? _partsTyped("keywords") : 0;
      if (btn) btn.disabled = true;
      _partsSet = null;
      _partsRender();
      _partsStatus(() => mode === "again" ? t("Looking for the last keyword files…")
        : t("Building the numbered keyword files… a large corpus takes minutes; the app stays usable."));
      _partsBusy = gen;
      try {
        let listing;
        try {
          listing = await api(urls[mode]);
        } catch (e) {
          if (gen !== _partsGen) return;
          // R1046 (row 1090): a refusal's detail is an object; its message is already the translated reason.
          const why = (e && ((typeof e.detail === "string" && e.detail) || e.message)) || t("unknown error");
          _partsStatus(() => e && e.status === 404 && mode === "again"
            ? t("No keyword files are kept on this machine yet — build them with the All keywords link.")
            : tf("Could not build the keyword files: {why}", {why}));
          return;
        }
        if (gen !== _partsGen) return;   // a newer button took the bar while this one waited
        if (mode === "again") {
          _partsOffer(listing, "keywords");
          await _partsSave(_PARTS_PER_CLICK, startAt || null);   // the click that asked is still alive
        } else {
          _partsReady(listing, "keywords");
        }
      } finally {
        if (_partsBusy === gen) _partsBusy = 0;   // an older request a newer press overtook never counts
        if (btn) btn.disabled = false;
      }
    }

    // THE ARCHIVE AS NUMBERED FILES, AGAIN (field session 2026-09-11, reshaped 2026-10-01).
    // It hands over the ALREADY-BUILT archive: itself when it fits one file, else files of at most 200 KB that each open on their own
    // and saves them from the typed part number on. It deliberately does NOT start a build:
    // "send it again" and "spend the next few hours rebuilding" are different asks, and a button
    // that quietly did the second when the operator meant the first would be the worst moment to
    // surprise them -- they are already trying to report a problem. With no archive built, it
    // says so and names the button that builds one.
    async function downloadDiagnosticsVolumes(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // TEMPLATES, not concatenated fragments (the frame translates, the value substitutes).
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const gen = ++_partsGen;
      const startAt = _partsTyped("diagnostics");   // read BEFORE the bar is cleared
      if (btn) btn.disabled = true;
      _partsSet = null;
      _partsRender();
      _partsStatus(() => t("Splitting the archive…"));
      _partsBusy = gen;
      try {
        let m;
        try {
          m = await api("/api/diagnostics/all-job/volumes");
        } catch (e) {
          if (gen !== _partsGen) return;
          // Three DIFFERENT facts, and only one of them is fixed by pressing the other
          // button: nothing built yet (404), a build in flight whose archive is not the
          // one on disk (409), and an actual failure. Read from the STRUCTURED
          // `e.status` that api() attaches, never by pattern-matching the message --
          // a message is prose and will be reworded.
          const status = e && e.status;
          // R1046 (row 1090): a refusal's detail is an object; its message is already the translated reason.
          const why = (e && ((typeof e.detail === "string" && e.detail) || e.message)) || t("unknown error");
          if (status === 404) {
            _partsStatus(() => t("Nothing is built yet — press the Diagnostics button first."));
          } else if (status === 409) {
            _partsStatus(() => t("A build is running — wait for it, then split the archive it produces."));
          } else {
            _partsStatus(() => tf("Could not split the archive: {why}", { why }));
          }
          return;
        }
        if (gen !== _partsGen) return;
        if (!((m && m.files) || []).length) {
          _partsStatus(() => tf("Could not split the archive: {why}", { why: t("the archive produced no volumes") }));
          return;
        }
        const ready = $("all-diag-status");
        if (ready) ooLive(ready, () => "");   // "the archive is ready, press again" is answered by this press
        _partsOffer(m, "diagnostics");
        await _partsSave(_PARTS_PER_CLICK, startAt || null);   // the click that asked is still alive
      } finally {
        if (_partsBusy === gen) _partsBusy = 0;   // an older request a newer press overtook never counts
        if (btn) btn.disabled = false;
      }
    }

    async function runAllDiagnostics(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const el = $("all-diag-status");
      // Row 361: every status line is a render, so it follows a language switch (ooLive).
      const set = (render) => { if (el) ooLive(el, render); };
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      const askedAt = _partsGen;   // what the bar was doing when this build was asked for
      if (btn) btn.disabled = true;
      set(() => t("Starting…"));
      try {
        // Start (idempotent: if one is already running the backend returns started:false and
        // we simply poll the in-flight build).
        // The mode rides the START call only, and is read at press time rather than stored: the
        // backend refuses to remember it for the same reason (a remembered "quick" would quietly
        // make a later gate-closing bundle quick too), and the box is empty again each time the
        // panel opens (R124). The profile is not sent: the panel has no light bundle since R122.
        const thoroughEl = $("diag-thorough");
        const mode = (thoroughEl && thoroughEl.checked) ? "thorough" : "quick";
        // S3: the operator's budget rides the start call too, Thorough only. An entry that is not a number of minutes above
        // zero is said so here and the build is not started, rather than read as "no limit" (the backend refuses it with 400).
        const budgetEl = $("diag-budget-min");
        const budgetRaw = (mode === "thorough" && budgetEl) ? String(budgetEl.value || "").trim() : "";
        if (budgetRaw && !(Number(budgetRaw) > 0 && Number.isFinite(Number(budgetRaw) * 60))) {
          set(() => t("The scan time limit must be a number of minutes above zero, or blank for none."));
          return;   // the finally below gives the button back
        }
        const budgetQs = budgetRaw ? "&budget_min=" + encodeURIComponent(budgetRaw) : "";
        // ``started: false`` is a build that was ALREADY running (another tab, the API, or this page before a reload):
        // this page follows it, and its status line says so, because the Thorough box applies to a build the person
        // starts, and a ticked box answered by a Quick build must not read as having been honoured.
        let followed = false;
        try {
          const began = await api("/api/diagnostics/all-job?mode=" + mode + budgetQs, { method: "POST" });
          followed = !!began && began.started === false;
        }
        catch (e) { /* a transient start failure still lets us poll an existing job */ }
        let miss = 0;
        // `settled` is the honesty latch: it is set by EVERY terminal branch, and whatever
        // ends the loop without it (the ceiling above all) owes the operator a sentence.
        let settled = false;
        const pollStart = Date.now();
        const deadline = pollStart + _ALL_DIAG_POLL_CEILING_MS;
        while (Date.now() < deadline) {
          let s;
          try { s = await api("/api/diagnostics/all-job/status"); miss = 0; }
          catch (e) {
            miss++;
            set(() => t("Connection hiccup — retrying…"));  // the JOB is still running server-side
            await sleep(Math.min(2000 * miss, 10000));  // backoff, capped
            if (miss > 30) { settled = true; set(() => t("Still building — check the task manager.")); break; }
            continue;
          }
          const state = s && s.state;
          if (state === "done" && s.ready) {
            _paintDiagAgain(s.last_archive);
            // The build is done: the page asks the server for the file or files to hand over (the
            // archive itself when it fits one file, else numbered files, five to a click) and never
            // opens /all-job/download, which stays for API callers.
            settled = true;
            set(() => t("Ready — preparing the download…"));
            let handOver = 0;   // files to hand over once the bar is set; the hand-over is outside the try
            let handSet = null;   // the set the bar was given for it, to tell whether it still holds it afterwards
            try {
              const m = await api("/api/diagnostics/all-job/volumes");
              // A listing with nothing in it is the same failure the "again" button names: say so
              // through the one catch below instead of announcing «all 0 files».
              if (!((m && m.files) || []).length) throw new Error(t("the archive produced no volumes"));
              // A finished build replaces the bar's set like any other button, so it takes a
              // number. It does NOT take the bar from the person's own work: a KEYWORD set they
              // have begun to save (a click handing files over included) is never cut, and a button
              // pressed while this build ran is the newer request, so its set (landed or still on
              // its way) keeps the bar. A press that ended with nothing to show (no archive yet, a
              // refusal) leaves the bar free for the finished archive. A DIAGNOSTICS set already on
              // the bar is another matter: this split has just replaced the previous archive's
              // files on the server, so an older set is dead and the bar is taken, and a set with
              // THIS archive's own files (the person pressed "again" between the server finishing
              // and this page noticing) is already the answer. Otherwise the archive waits for its
              // own "again" button. Everything from here to the take is one tick.
              const bar = _partsSet;
              const filesOf = (files) => (files || []).map((f) => f.name).sort().join("\n");
              const keywordsOnBar = !!bar && bar.kind === "keywords";
              const pressedSince = _partsGen !== askedAt;
              if (bar && bar.kind === "diagnostics" && filesOf(bar.files) === filesOf(m && m.files)) {
                set(() => "");   // already on the bar: the earlier press fetched this very archive
              } else if ((keywordsOnBar && bar.offered.size > 0)
                         || (pressedSince && ((!bar && _partsBusy === _partsGen) || keywordsOnBar))) {
                set(() => t("The Diagnostics file is ready. Use “Save the last Diagnostics again” below to save it."));
              } else {
                ++_partsGen;
                set(() => "");
                handSet = _partsReady(m, "diagnostics");
                handOver = m.files.length;
              }
            } catch (e) {
              // The new set is built beside the previous one and moved in whole, so a failed split
              // leaves the previous archive's files on the server: a diagnostics set on the bar does
              // not point at files that are gone, it is of the PREVIOUS archive, and the person asked
              // for the new one. Offered beside "Could not split the archive" it would hand them last
              // bundle's files as this bundle's, so every failure empties such a bar (whatever the set
              // is doing, an "again" that had just fetched THIS archive's set included when only the
              // answer was lost) except a 404 (no archive) and a 409 (another build is running), which
              // are refused before any work and say so in the sentences the press path uses.
              const status = e && e.status;
              if (_partsSet && _partsSet.kind === "diagnostics" && !(status === 404 || status === 409)) {
                ++_partsGen; _partsSet = null; _partsRender();
                const barEl = $("parts-bar"), line = $("parts-status");
                if (line) ooLive(line, () => "");
                if (barEl) barEl.hidden = true;
              }
              if (status === 404) {
                set(() => t("Nothing is built yet — press the Diagnostics button first."));
              } else if (status === 409) {
                set(() => t("A build is running — wait for it, then split the archive it produces."));
              } else {
                set(() => tf("Could not split the archive: {why}", { why: (e && (e.detail || e.message)) || t("unknown error") }));
              }
            }
            // OUTSIDE the try above, because what it answers is «could not split»: a throw here
            // (nothing is expected to throw) is a bug in the hand-over, not a failed split, and
            // must neither say so nor empty a bar that holds a good set. It propagates to the
            // button, which re-enables itself, and the page's error report carries it.
            if (handOver > 0) {
              _partsShow(btn);
              // A set that fits one click (the five files a click saves; no split set in the
              // 2026-10-06 reports was larger than two: the manifest and one part) is handed to
              // the browser now, because the person pressed «Diagnostics» to GET these files
              // and a finished build that only offers a second button is the failure that was
              // reported (the maintainer's words, 2026-10-06: the full run «did not work», «again»
              // had to be pressed; our reading of them, not a numbered ruling). The build spent
              // the click that started it, so a browser may ask once to allow several downloads,
              // or refuse without telling the page: the line says «Asked your browser», never
              // «saved», and the «Save the last Diagnostics again» link under it sends the same files again. A
              // larger set still waits for the button, five to a click.
              if (handOver <= _PARTS_PER_CLICK) {
                await _partsSave(_PARTS_PER_CLICK);
                // The last line of the save replaced the sentence _partsReady wrote about the
                // browser's several-downloads question, and this hand-over (no click of the
                // person's own, minutes after the press) is the case that question is for: a
                // person whose second file is held by it must still read what to do about it, not
                // only «check that they all arrived». It goes back after the save's line, for a
                // set of two files or more, and only while the bar still holds this set.
                const line = $("parts-status");
                if (handSet && _partsSet === handSet && handOver > 1 && line) {
                  const prev = _partsStatusRender;
                  _partsStatus(() => (prev ? prev() : (line.textContent || "")) + " " + t("Your browser may ask once to allow several downloads: allow them."));
                }
              }
            }
            break;
          }
          if (state === "error") { settled = true; set(() => t("Build failed:") + " " + (s.error || t("unknown error"))); break; }
          if (state === "cancelled") { settled = true; set(() => t("Build cancelled.")); break; }
          if (state === "done") { settled = true; set(() => t("Done — check the task manager for the file.")); break; }
          // running / idle: show live progress — "member i/N · name · elapsed" (the DIAGNOSE-
          // THE-DIAGNOSTICS run-journal ruling): i/N + name already ride the existing
          // done/total/detail fields, elapsed is computed client-side from started_at so no new
          // backend field is needed for this line.
          // `done` is the count of members COMPLETED so far (0 while the first one is
          // still running), so the human-facing "member i/N" is done+1, capped at N.
          const memberPos = (s.done != null && s.total)
            ? "member " + Math.min(s.done + 1, s.total) + "/" + s.total : "";
          const member = s.detail ? (memberPos ? memberPos + " · " + s.detail : s.detail) : memberPos;
          const elapsedS = s.started_at ? Math.max(0, Math.round(Date.now() / 1000 - s.started_at)) : null;
          const elapsed = elapsedS != null ? " · " + elapsedS + "s" : "";
          const pct = (s.progress && s.progress.percent != null) ? " " + s.progress.percent + "%" : "";
          set(() => (followed ? t("A build was already running, so this page follows it. The Thorough box applies to a build you start.") + " " : "")
            + t("Building in the background…") + pct + (member ? " · " + member : "") + elapsed);
          // 2 s keeps a short build feeling immediate; past the first two minutes this is a
          // long haul and a 2 s poll for hours is the polling storm the 2026-06-13 field log
          // already complained about, for a line that changes every few minutes at most.
          await sleep(Date.now() - pollStart > 120000 ? 5000 : 2000);
        }
        // The ceiling, or any other way out that never saw a terminal state. The build is
        // still running server-side; say that rather than leaving the last progress line
        // standing as if it were the outcome.
        if (!settled) set(() => t("Still building — check the task manager."));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // P0 data-safety validation (S1.2): the push-button v0.2.0 acceptance run. Starts the
    // background job (POST with dest_dir + backup passphrase), clears the passphrase field the
    // moment it is handed to the backend, then polls status and renders the per-check verdicts +
    // the download links. The heavy work runs server-side on the job thread; a 100 GB backup is
    // slow, so the poll ceiling is generous but bounded (never infinite). No score.
    // ---- Unattended run (2026-08-12 field ask) -------------------------------
    // ONE button pressed before a multi-day absence, and ONE that hands the log back.
    // The log call is a plain file read on the server (it never scans the corpus), so
    // "Copy log" is safe to press mid-run on a slow machine with jobs still going.
    async function unattendedStart(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("unatt-status");
      const set = (render) => ooLive(el, render);   // row 361/365: the line follows a language switch
      const note = (($("unatt-note") && $("unatt-note").value) || "").trim();
      // Invariant #14: the arming goes ONLINE (the server clears the kill switch), so the
      // press passes the ONE consent popup like every other offline->online transition.
      // Found while composing this button into the 0.4 release run (2026-09-18).
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Start the unattended run (goes online: continuous collection and the qualification drain)"))) return;
      if (btn) btn.disabled = true;
      set(() => t("Arming…"));
      try {
        const r = await api("/api/system/unattended/start", {
          method: "POST", body: JSON.stringify({ note }),
        });
        const q = (r && r.qualification) || {};
        // Say what it DECIDED, not just that it started — a run that declined to
        // qualify must read as a decision, never as one that found nothing to do.
        const qtxt = () => (q.started
          ? t("source qualification running")
          : t("source qualification not started") + " — " + (q.reason || ""));
        set(() => t("Armed.") + " " + t("Collecting") + " · " + qtxt());
      } catch (e) {
        const msg = (e && e.message) || "";   // the server's words are data
        set(() => t("Could not arm:") + " " + msg);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function unattendedLog(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("unatt-status"); const box = $("unatt-log");
      const set = (render) => ooLive(el, render);   // row 361/365: the line follows a language switch
      if (btn) btn.disabled = true;
      set(() => t("Reading…"));
      try {
        const r = await api("/api/system/unattended/log");
        const text = (r && r.text) || "";
        if (box) { box.style.display = "block"; box.value = text; box.focus(); box.select(); }
        // Clipboard is best-effort: it needs a secure context and focus, and neither is
        // guaranteed. The textarea above is the real hand-off — already selected — so a
        // refused clipboard costs nothing and is never reported as success.
        let copied = false;
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            copied = true;
          }
        } catch (_e) { copied = false; }
        set(() => (copied ? t("Copied to the clipboard.") : t("Ready below — select and copy.")));
      } catch (e) {
        const msg = (e && e.message) || "";   // the server's words are data
        set(() => t("Could not read the log:") + " " + msg);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function unattendedStop(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("unatt-status");
      if (btn) btn.disabled = true;
      try {
        await api("/api/system/unattended/stop", { method: "POST", body: JSON.stringify({}) });
        ooLive(el, () => t("Disarmed. Collection is untouched — use airplane mode to stop it."));
      } catch (e) {
        ooLive(el, () => t("Could not disarm:") + " " + ((e && e.message) || ""));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function runP0Validation(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("p0-status"); const out = $("p0-result");
      const set = (render) => ooLive(el, render);   // row 361: the line follows a language switch
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      const dest = (($("p0-dest") && $("p0-dest").value) || "").trim();
      const pass = ($("p0-pass") && $("p0-pass").value) || "";
      if (!dest || !pass) { set(() => t("Enter a destination directory and a backup passphrase first.")); return; }
      if (btn) btn.disabled = true;
      ooLiveHtml(out, () => "");
      set(() => t("Starting…"));
      try {
        try {
          await api("/api/diagnostics/p0-validation", {
            method: "POST", body: JSON.stringify({ dest_dir: dest, passphrase: pass }),
          });
        } catch (e) {
          set(() => t("Could not start:") + " " + ((e && e.message) || t("check the destination path.")));
          return;
        }
        // Hand-off done: clear the passphrase from the field (never keep a secret in the DOM).
        if ($("p0-pass")) $("p0-pass").value = "";
        let miss = 0;
        // Same honesty latch as the all-diagnostics poller above, for the same reason: a
        // fixed-iteration loop that fell out silently froze the status on its last progress
        // line, which reads as a crash. A P0 run against a multi-GB corpus can outlive any
        // ceiling worth setting, so the ceiling reports rather than just stopping.
        let settled = false;
        const p0Deadline = Date.now() + 6 * 60 * 60 * 1000;
        while (Date.now() < p0Deadline) {
          let s;
          try { s = await api("/api/diagnostics/p0-validation/status"); miss = 0; }
          catch (e) {
            miss++;
            set(() => t("Connection hiccup — retrying…"));  // the JOB is still running server-side
            await sleep(Math.min(2000 * miss, 10000));
            if (miss > 30) { settled = true; set(() => t("Still running — check the task manager.")); break; }
            continue;
          }
          const state = s && s.state;
          if (state === "done" && s.ready) { settled = true; set(() => t("Done.")); renderP0Result(out, (s.result && s.result.report) || {}); break; }
          if (state === "error") { settled = true; set(() => t("Validation failed:") + " " + (s.error || t("unknown error"))); break; }
          if (state === "cancelled") { settled = true; set(() => t("Validation cancelled.")); break; }
          if (state === "done") { settled = true; set(() => t("Done — check the task manager for the report.")); break; }
          const member = s.detail ? " · " + s.detail : "";
          set(() => t("Running in the background…") + member);
          await sleep(2000);
        }
        if (!settled) set(() => t("Still running — check the task manager."));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function renderP0Result(out, rep) {
      if (!out) return;
      // Row 361: drawn through ooLiveHtml, so the verdicts, the server's reasons and the links follow a switch.
      ooLiveHtml(out, () => _p0ResultHtml(rep));
    }
    function _p0ResultHtml(rep) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Audit finding 2026-07-17 (M7): this used to shadow the real module-level esc()
      // (top of file) with a fallback to a non-existent global `escapeHtml`, which never
      // exists -- so every esc() call below silently ran as a no-op passthrough into
      // out.innerHTML (an XSS sink). Use the real escaper.
      const order = [
        ["p0_1_backup", "P0.1 backup"], ["p0_1_verify", "P0.1 verify"],
        ["p0_2_restore", "P0.2 restore"], ["p0_4_unlock", "P0.4 unlock"],
        ["p0_3_collector", "P0.3 collector"],
      ];
      const checks = rep.checks || {};
      let rows = "";
      order.forEach(([k, label]) => {
        const c = checks[k]; if (!c) return;
        const v = c.verdict || "?";
        const color = v === "pass" ? "var(--ok)" : (v === "fail" ? "var(--err)" : "var(--caveat)");
        rows += '<div><span style="color:' + color + ';font-weight:600">[' + esc(v.toUpperCase())
          + ']</span> ' + esc(label) + ' — ' + ooSaidHtml(c, "reason") + '</div>';
      });
      const sum = rep.summary || {};
      return rows
        + '<div style="margin-top:4px">' + esc(sum.pass || 0) + ' pass · ' + esc(sum.fail || 0)
        + ' fail · ' + esc(sum.not_measurable_here || 0) + ' not-measurable-here</div>'
        + '<div class="hint">' + esc(sum.note || "") + '</div>'
        + '<div style="margin-top:4px"><a href="/api/diagnostics/p0-validation/download?format=json" target="_blank">'
        + t("Download report (.json)") + '</a> · <a href="/api/diagnostics/p0-validation/download?format=txt" target="_blank">'
        + t("readable (.txt)") + '</a></div>';
    }

    async function cancelP0Validation() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try { await api("/api/diagnostics/p0-validation/cancel", { method: "POST" }); } catch (e) { /* idempotent */ }
      ooLive($("p0-status"), () => t("Cancelling…"));
    }

    // ---- The 0.4 release run (2026-09-18) --------------------------------------------
    // ONE press that sequences the board's operator rows (src/monitoring/release_run.py):
    // the P0 trio into a dated backup folder, the committed fresh-install restore, the
    // >= 72 h soak, the end-of-window readings, one report with a status per row.
    // Mirrors runP0Validation: start (the passphrase leaves the DOM the moment it is
    // handed over), poll with the same honesty latch, render the rows + download links.
    // The run goes ONLINE for the soak, so the press passes the ONE consent popup
    // (invariant #14) BEFORE anything starts -- a job that flips the kill switch on the
    // server is still an offline->online transition the operator must consent to.
    function _rrParams(profile) {
      const dest = (($("rr-dest") && $("rr-dest").value) || "").trim();
      const pass = ($("rr-pass") && $("rr-pass").value) || "";
      const legacy = (($("rr-legacy") && $("rr-legacy").value) || "").trim();
      const hoursRaw = parseFloat(($("rr-hours") && $("rr-hours").value) || "72");
      const hours = (isFinite(hoursRaw) && hoursRaw > 0) ? hoursRaw : 72;
      return {
        dest_dir: dest, passphrase: pass, profile: profile,
        soak_hours: hours,
        include_newsletters: !!($("rr-newsletters") && $("rr-newsletters").checked),
        online_probes: !!($("rr-probes") && $("rr-probes").checked),
        run_row5_quarantine: !!($("rr-row5") && $("rr-row5").checked),
        legacy_backup_path: legacy,
      };
    }

    function _rrRenderReport(out, rep) {
      if (!out) return;
      ooLiveHtml(out, () => _rrReportHtml(rep));   // row 361: follows a language switch
    }
    function _rrReportHtml(rep) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = (rep && rep.board_rows) || [];
      let html = "";
      rows.forEach((r) => {
        const v = String(r.status || "?");
        const color = v === "measured" ? "var(--ok)" : (v === "error" || v === "refused" ? "var(--err)" : "var(--caveat)");
        html += '<div><span style="color:' + color + ';font-weight:600">[' + esc(v.toUpperCase())
          + ']</span> ' + esc(r.row) + ' — ' + esc(r.clause || "")
          + (r.note ? '<div class="hint" style="margin-left:14px">' + esc(r.note) + '</div>' : '') + '</div>';
      });
      const sum = (rep && rep.summary) || {};
      const tally = sum.rows_by_status || {};
      const tallyTxt = Object.keys(tally).map((k) => esc(k) + " " + esc(tally[k])).join(" · ");
      const warns = ((rep && rep.warnings) || []).map((w) => '<div class="hint">' + esc(w) + '</div>').join("");
      const soak = (rep && rep.soak) || {};
      const soakTxt = soak.hours_requested != null
        ? ('<div>' + esc(soak.elapsed_hours) + ' / ' + esc(soak.hours_requested) + ' h · ' + esc(soak.ended_by || "") + '</div>') : "";
      return html + soakTxt
        + '<div style="margin-top:4px">' + tallyTxt + (rep && rep.interim ? ' · INTERIM' : '') + '</div>'
        + warns
        + '<div class="hint">' + esc(sum.note || "") + '</div>'
        + '<div style="margin-top:4px"><a href="/api/diagnostics/release-run/download?format=json" target="_blank">'
        + t("Download report (.json)") + '</a> · <a href="/api/diagnostics/release-run/download?format=txt" target="_blank">'
        + t("readable (.txt)") + '</a></div>';
    }

    // The poll, shared by the start button and "Check now". Returns when the run reaches
    // a terminal state, the poll ceiling passes, or the status says the run is not live.
    // `set` takes a RENDER (row 361): the status line is drawn through ooLive and follows a language switch.
    async function _rrPoll(set, out, opts) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      const once = !!(opts && opts.once);
      let miss = 0;
      let settled = false;
      // A soak is days long; the panel poll is not the record (the state file is), so
      // the ceiling is short and the line says where to look afterwards.
      const deadline = Date.now() + (once ? 0 : 10 * 60 * 1000);
      do {
        let s;
        try { s = await api("/api/diagnostics/release-run/status"); miss = 0; }
        catch (e) {
          miss++;
          set(() => t("Connection hiccup — retrying…"));
          await sleep(Math.min(2000 * miss, 10000));
          if (miss > 30) { settled = true; set(() => t("Still running — check the task manager.")); break; }
          continue;
        }
        const state = s && s.state;
        const p = (s && s.persisted) || {};
        if (s && s.interrupted) {
          settled = true;
          _rrResumePlan = s.resumable ? (s.resume || {}) : null;
          const rb = $("rr-resume-btn");
          if (rb) rb.style.display = s.resumable ? "" : "none";
          const plan = _rrResumePlan;   // this reading's plan, so a repaint redraws what this reading said
          set(() => t("Interrupted — the app restarted during phase") + " " + (p.phase || "?") + " · "
            + (s.resumable
                ? (plan.unlock_needed
                    ? t("press Resume run with the backup passphrase — the backup or the restore is still owed; the measured phases are kept.")
                    : t("press Resume run — the measured phases are kept and the soak starts a new stretch (the bar is continuous)."))
                : t("the soak window ended there; press the button again for a new window.")));
          break;
        }
        if (state === "done" && s.ready) { settled = true; set(() => t("Done.")); _rrRenderReport(out, (s.result && s.result.report) || {}); break; }
        if (state === "error") { settled = true; set(() => t("Failed:") + " " + (s.error || t("unknown error"))); break; }
        if (state === "cancelled") {
          settled = true; set(() => t("Cancelled."));
          if (s.result && s.result.report) _rrRenderReport(out, s.result.report);
          break;
        }
        if (state === "done") { settled = true; set(() => t("Done — check the task manager for the report.")); break; }
        if (state !== "running") {
          settled = true;
          set(() => p.run_id ? (t("Not running.") + " · " + (p.outcome || "") + " · " + (p.phase || "")) : t("Not running."));
          break;
        }
        const member = s.detail ? " · " + s.detail : "";
        set(() => t("Running in the background…") + member);
        if (once) { settled = true; break; }
        await sleep(5000);
      } while (Date.now() < deadline);
      if (!settled) set(() => t("Still running — check the task manager."));
    }

    // The run opens the network long after this press (the backup and the restores come first), so the popup says so, and an app
    // that is online already, which gets no popup, is asked in a plain confirmation. Airplane mode in between wins (release_run.py).
    function _rrLater(what, t) {
      const later = t("A backup and test restores may come first, so this run may go online hours after this press, without asking again. If you turn airplane mode on in the meantime, it stays offline.");
      return {shadow: later, confirmIfOnline: what + "\n\n" + later};
    }

    async function releaseRunStart(btn, profile) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("rr-status"); const out = $("rr-result");
      const set = (render) => ooLive(el, render);   // row 361: the line follows a language switch
      const params = _rrParams(profile || "release-scale");
      if (!params.dest_dir || !params.passphrase) { set(() => t("Enter a destination directory and a backup passphrase first.")); return; }
      // The consent, at the press: the run goes online for the soak.
      const what = t("Run the 0.4 release run (goes online for the collection soak, the Wikipedia lane and the probes)");
      if (typeof ensureOnline !== "function" || !await ensureOnline(what, _rrLater(what, t))) return;
      if (btn) btn.disabled = true;
      ooLiveHtml(out, () => "");
      set(() => t("Starting…"));
      try {
        try {
          await api("/api/diagnostics/release-run", { method: "POST", body: JSON.stringify(params) });
        } catch (e) {
          set(() => t("Could not start:") + " " + ((e && e.message) ? t(e.message) : t("check the destination path.")));
          return;
        }
        // Hand-off done: the passphrase leaves the DOM now.
        if ($("rr-pass")) $("rr-pass").value = "";
        await _rrPoll(set, out, {});
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function releaseRunStatus(btn) {
      const el = $("rr-status"); const out = $("rr-result");
      const set = (render) => ooLive(el, render);   // row 361: the line follows a language switch
      if (btn) btn.disabled = true;
      try {
        await _rrPoll(set, out, { once: true });
        // Whatever the live state, the newest saved report (final or interim) is worth
        // showing on a check -- it is the thing a returning operator came for.
        try {
          const last = await api("/api/diagnostics/release-run/last");
          if (last && last.available) _rrRenderReport(out, last);
        } catch (_e) { /* the status line already says what is known */ }
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function releaseRunCollect(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("rr-status");
      const set = (render) => ooLive(el, render);
      if (btn) btn.disabled = true;
      try {
        const r = await api("/api/diagnostics/release-run/collect", { method: "POST" });
        set(() => r && r.requested ? t("Collect requested — the soak ends now and the report follows.") : t("No run is in progress."));
      } catch (e) {
        set(() => t("Failed:") + " " + ((e && e.message) || ""));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function releaseRunCancel() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try { await api("/api/diagnostics/release-run/cancel", { method: "POST" }); } catch (e) { /* idempotent */ }
      ooLive($("rr-status"), () => t("Cancelling…"));
    }

    // The resume (2026-09-18): the run the app restarted out of continues under the
    // same run id -- every measured phase kept, the backup and the restore never
    // redone once they finished (a restore that failed is retaken), the soak a NEW
    // stretch (the bar is continuous). The passphrase is asked for only when the
    // status said the backup or the restore is still owed.
    let _rrResumePlan = null;
    async function releaseRunResume(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("rr-status"); const out = $("rr-result");
      const set = (render) => ooLive(el, render);   // row 361: the line follows a language switch
      const plan = _rrResumePlan || {};
      const pass = ($("rr-pass") && $("rr-pass").value) || "";
      if (plan.unlock_needed && !pass) { set(() => t("Enter the backup passphrase to resume: the backup or the restore is still owed.")); return; }
      // The consent, at the press: a resume goes online again for the soak.
      const what = t("Resume the 0.4 release run (goes online again for the collection soak, the Wikipedia lane and the probes)");
      if (typeof ensureOnline !== "function" || !await ensureOnline(what, _rrLater(what, t))) return;
      if (btn) btn.disabled = true;
      set(() => t("Resuming…"));
      try {
        try {
          await api("/api/diagnostics/release-run/resume", { method: "POST", body: JSON.stringify({ passphrase: pass }) });
        } catch (e) {
          set(() => t("Could not resume:") + " " + ((e && e.message) ? t(e.message) : ""));
          return;
        }
        if ($("rr-pass")) $("rr-pass").value = "";
        if (btn) btn.style.display = "none";
        await _rrPoll(set, out, {});
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ---- The chronology (2026-09-18, maintainer-asked) ---------------------- //
    // Read on a press (this section fetches nothing on open); the "since the last
    // restart" figure then ticks client-side from the reading, no poll. The
    // geometry is ooTimeline (src/static/ootimeline.js, pure); this is the wiring:
    // fetch, the summary strip, the SVG, wheel/drag/double-click on the time axis.
    let _chronoData = null, _chronoSpan = null, _chronoTimer = null, _chronoReadAt = 0;
    let _chronoDrag = null, _chronoWindowBound = false, _chronoView = null;
    const _chronoDur = (s) => (window.ooTimeline ? ooTimeline.fmtDur(s) : String(s));
    const _chronoWhen = (iso) => (iso ? ((typeof fmtDateTime === "function") ? fmtDateTime(iso) : String(iso)) : "—");

    async function loadChronology(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const st = $("chrono-status");
      const set = (render) => ooLive(st, render);   // row 361: the line follows a language switch
      const anchor = ($("chrono-anchor") && $("chrono-anchor").value) || "run";
      if (btn) btn.disabled = true;
      try {
        const d = await api("/api/diagnostics/chronology?anchor=" + encodeURIComponent(anchor));
        _chronoData = d; _chronoSpan = null; _chronoReadAt = Date.now();
        _chronoRender(d);
        set(() => t("Read from the session ledger") + " · " + _chronoWhen(d.generated_at));
      } catch (e) {
        set(() => t("Failed:") + " " + ((e && e.message) || ""));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function _chronoSummaryHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const s = d.summary || {};
      // Laid out inline: the `.vr` row styling belongs to the task-manager window and
      // does not reach this panel, and a label glued to its value is unreadable.
      const row = (k, v, title) => '<div style="display:flex;gap:10px;align-items:baseline;flex-wrap:wrap"><span class="muted" style="min-width:230px">'
        + esc(k) + '</span><b' + (title ? ' title="' + esc(title) + '"' : '') + '>' + v + '</b></div>';
      const rows = [];
      if (!s.anchor_at) return '<div class="muted">' + esc(t("No session has been recorded yet — the ledger begins with this build's first boot.")) + '</div>';
      rows.push(row(t("Since"), esc(_chronoWhen(s.anchor_at))));
      if (s.anchor_basis) rows.push('<div class="hint">' + esc(s.anchor_basis) + '</div>');
      rows.push(row(t("Wall clock"), esc(_chronoDur(s.wall_clock_s))));
      rows.push(row(t("Running (all stretches added up)"), esc(_chronoDur(s.uptime_total_s))
        + (s.uptime_share != null ? ' <span class="muted">· ' + Math.round(s.uptime_share * 100) + '%</span>' : ''),
        t("The sum of every stretch — reported beside the bar, and not the bar.")));
      rows.push(row(t("Not running"), s.downtime_s == null
        ? esc(t("unknown — a session's end has no time")) : esc(_chronoDur(s.downtime_s))));
      rows.push(row(t("Restarts"), esc(String(s.restarts != null ? s.restarts : "—"))
        + (s.unclean_ends ? ' <span class="muted">· ' + esc(tf("{n} unclean end(s)", { n: s.unclean_ends })) + '</span>' : '')
        + (s.suspends ? ' <span class="muted">· ' + esc(tf("{n} suspend(s)", { n: s.suspends })) + '</span>' : '')));
      rows.push(row(t("Since the last restart"), '<span id="chrono-since-restart">' + esc(_chronoDur(s.since_last_restart_s)) + '</span>'));
      if (s.longest_stretch) {
        rows.push(row(t("Longest continuous stretch"), esc(_chronoDur(s.longest_stretch.seconds))
          + ' <span class="muted">· ' + esc(_chronoWhen(s.longest_stretch.started_at)) + ' → '
          + (s.longest_stretch.current ? esc(t("now")) : esc(_chronoWhen(s.longest_stretch.ended_at))) + '</span>'));
      }
      // THE BAR IS CONTINUOUS COLLECTION (gate row B; RR-10, 2026-09-24). It is read off the
      // collection loop's own start/stop records, and it is UNKNOWN -- never "not yet" -- when
      // no session in the window recorded them. The process staying up is the clause's other
      // half, shown on its own row so a process that ran five days with its collector
      // stopped (Lenn) can never read as a reached bar.
      const coll = s.collection || null;
      if (coll && coll.longest_stretch) {
        rows.push(row(t("Longest collection stretch"), esc(_chronoDur(coll.longest_stretch.seconds))
          + ' <span class="muted">· ' + esc(_chronoWhen(coll.longest_stretch.started_at)) + ' → '
          + (coll.longest_stretch.current ? esc(t("now")) : esc(_chronoWhen(coll.longest_stretch.ended_at))) + '</span>',
          coll.method || ""));
      }
      const bar = s.bar_reached == null
        ? t("unknown — nothing in this window recorded when collection ran")
        : (s.bar_reached
          ? tf("reached at {when}", { when: _chronoWhen(s.bar_reached_at) })
          : (s.hours_remaining_on_current_stretch != null
              ? tf("not yet — {h} h more on the current collection stretch (stopping collection, a restart or a suspend starts it over)", { h: s.hours_remaining_on_current_stretch })
              : t("not yet — collection is not running")));
      rows.push(row(tf("{h} h continuous bar", { h: s.bar_hours }), esc(bar), s.method || ""));
      const pb = s.process_bar || null;
      if (pb) {
        const pv = pb.reached
          ? tf("{h} h reached at {when} — the process's half of the clause, not the bar", { h: s.bar_hours, when: _chronoWhen(pb.reached_at) })
          : (pb.hours_remaining_on_current_stretch != null
              ? tf("not yet — {h} h more on the current stretch", { h: pb.hours_remaining_on_current_stretch })
              : t("not yet — no stretch is running"));
        rows.push(row(t("Process up without a break"), esc(pv)));
      }
      const cav = (s.caveats || []).map((c) => '<div class="hint">' + esc(c) + '</div>').join("");
      return rows.join("") + cav;
    }

    function _chronoRender(d) {
      const sum = $("chrono-summary");
      // Row 361: the summary is built from t()/tf() frames and the timeline below it too, so both
      // keep out of the walker and are drawn again on a switch (chronoRepaint, from app-boot's
      // oo:langchange listener). Not through ooLive: the live counter inside the summary is written
      // every second, which the helper would read as a foreign write and stop following the switch.
      if (sum) { sum.setAttribute("data-i18n-dyn", ""); sum.innerHTML = _chronoSummaryHtml(d); }
      _chronoDraw(d);
      // The live counter: the fetched figure plus the seconds since it was read.
      if (_chronoTimer) clearInterval(_chronoTimer);
      const base = (d.summary || {}).since_last_restart_s;
      if (base != null) {
        _chronoTimer = setInterval(() => {
          const el = $("chrono-since-restart");
          if (!el) { clearInterval(_chronoTimer); _chronoTimer = null; return; }
          el.textContent = _chronoDur(base + (Date.now() - _chronoReadAt) / 1000);
        }, 1000);
      }
    }

    // Row 361: the summary and the timeline redraw from the reading they hold; never fetches, and
    // only once a reading has been drawn (a panel nobody opened stays as it is).
    function chronoRepaint() {
      const sum = $("chrono-summary");
      if (_chronoData && sum && sum.children.length) _chronoRender(_chronoData);
    }

    function _chronoDraw(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("chrono-timeline");
      if (!host || !window.ooTimeline) return;
      const width = Math.max(320, host.clientWidth || (host.parentElement ? host.parentElement.clientWidth : 0) || 800);
      const now = Date.now();
      const L = ooTimeline.layout(d, { width: width, now: now, padL: 76, padR: 10,
                                       t0: _chronoSpan ? _chronoSpan.t0 : undefined, t1: _chronoSpan ? _chronoSpan.t1 : undefined });
      if (!_chronoSpan) _chronoSpan = { t0: L.t0, t1: L.t1 };
      // Row 361: the timeline and its legend draw through ooLiveHtml/ooLive, so a language switch redraws their
      // labels and hovers from this layout. The SVG is re-created by every draw, so its listeners live on the HOST,
      // bound once, and read the layout last drawn.
      _chronoView = { d: d, L: L };
      ooLiveHtml(host, () => _chronoSvgHtml(L, width));
      ooLive($("chrono-legend"), () => t("Wheel = zoom at the cursor · drag = pan · double-click = the whole span · hover a bar for the exact reading. Hatched = suspend; dotted outline = no record; dashed end = the end has no time."));
      if (host.dataset.chronoBound) return;
      host.dataset.chronoBound = "1";
      const tAt = (clientX) => {
        const svg = $("chrono-svg"), V = _chronoView.L;
        const r = svg ? svg.getBoundingClientRect() : { left: 0 };
        return V.t0 + (clientX - r.left - V.padL) / Math.max(1, V.plotW) * (V.t1 - V.t0);
      };
      host.addEventListener("wheel", (ev) => {
        if (!_chronoView || !ev.target.closest || !ev.target.closest("#chrono-svg")) return;
        ev.preventDefault();
        _chronoSpan = ooTimeline.zoomAround(_chronoSpan, tAt(ev.clientX), ev.deltaY > 0 ? 1.25 : 0.8, _chronoView.L.full);
        _chronoDraw(_chronoView.d);
      }, { passive: false });
      // The drag: ONE pair of window listeners for the life of the page (the SVG is
      // re-created on every zoom or pan, so binding them per render would stack).
      host.addEventListener("mousedown", (ev) => {
        if (!_chronoView || !ev.target.closest || !ev.target.closest("#chrono-svg")) return;
        const V = _chronoView;
        _chronoDrag = { x: ev.clientX, t0: _chronoSpan.t0, t1: _chronoSpan.t1, plotW: V.L.plotW, full: V.L.full, data: V.d };
      });
      if (!_chronoWindowBound) {
        _chronoWindowBound = true;
        window.addEventListener("mousemove", (ev) => {
          const g = _chronoDrag;
          if (!g) return;
          const dt = -(ev.clientX - g.x) / Math.max(1, g.plotW) * (g.t1 - g.t0);
          _chronoSpan = ooTimeline.pan({ t0: g.t0, t1: g.t1 }, dt, g.full);
          _chronoDraw(g.data);
        });
        window.addEventListener("mouseup", () => { _chronoDrag = null; });
      }
      host.addEventListener("dblclick", (ev) => {
        if (!_chronoView || !ev.target.closest || !ev.target.closest("#chrono-svg")) return;
        const full = _chronoView.L.full;
        _chronoSpan = { t0: full.t0, t1: full.t1 };
        _chronoDraw(_chronoView.d);
      });
    }
    function _chronoSvgHtml(L, width) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const H = L.height;
      const parts = [];
      parts.push('<svg id="chrono-svg" width="' + width + '" height="' + H + '" viewBox="0 0 ' + width + ' ' + H + '" role="img" '
        + 'aria-label="' + esc(t("Chronology timeline: sessions, the release run, events")) + '" '
        + 'style="display:block;background:var(--panel2);border:1px solid var(--border);border-radius:8px;cursor:crosshair;font-size:10px;user-select:none">');
      parts.push('<defs><pattern id="chrono-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        + '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--caveat)" stroke-width="2"/></pattern></defs>');
      const rowLabel = (y, h, label) => '<text x="4" y="' + (y + h - 5) + '" fill="var(--muted)">' + esc(label) + '</text>';
      parts.push(rowLabel(L.rows.sessions.y + 2, L.rows.sessions.h, t("sessions")));
      parts.push(rowLabel(L.rows.run.y + 2, L.rows.run.h, t("release run")));
      parts.push(rowLabel(L.rows.events.y + 2, L.rows.events.h, t("events")));
      // ticks
      L.ticks.forEach((k) => {
        parts.push('<line x1="' + k.x + '" y1="0" x2="' + k.x + '" y2="' + (H - 16) + '" stroke="var(--border)" stroke-width="1"/>');
        parts.push('<text x="' + (k.x + 2) + '" y="' + (H - 4) + '" fill="var(--muted)">' + esc(k.label) + '</text>');
      });
      // gaps (drawn first: an outline behind the bars)
      L.gaps.forEach((g) => {
        const title = g.unknown
          ? tf("No record until the boot at {to}; the previous end has no time.", { to: _chronoWhen(g.to) })
          : tf("No record for {dur}: {from} → {to}. The app cannot know what happened while it was not running.", { dur: _chronoDur(g.seconds), from: _chronoWhen(g.from), to: _chronoWhen(g.to) });
        parts.push('<rect x="' + g.x + '" y="' + (g.y + 3) + '" width="' + g.w + '" height="' + (g.h - 4) + '" fill="none" stroke="var(--muted)" '
          + 'stroke-dasharray="3 3" title="' + esc(title) + '"/>');
      });
      // sessions: the base bar, then each stretch
      L.sessions.forEach((s) => {
        if (s.x == null) return;
        const kind = s.current ? t("running now") : (s.unknown ? t("end unknown") : (s.clean ? t("clean shutdown") : t("unclean end")));
        const title = tf("Session {id}: {from} → {to} · {kind} · up {dur}", {
          id: String(s.session_id || "").slice(0, 16), from: _chronoWhen(s.started_at),
          to: s.ended_at ? _chronoWhen(s.ended_at) : (s.current ? t("now") : t("unknown")),
          kind: kind, dur: s.uptime_s != null ? _chronoDur(s.uptime_s) : "—" }) + (s.end_basis ? " · " + s.end_basis : "");
        parts.push('<rect x="' + s.x + '" y="' + (s.y + 3) + '" width="' + s.w + '" height="' + (s.h - 4) + '" fill="var(--panel)" '
          + (s.unknown ? 'stroke="var(--caveat)" stroke-dasharray="2 2" ' : 'stroke="var(--border)" ') + 'title="' + esc(title) + '"/>');
        s.stretches.forEach((st) => {
          const col = st.unknown ? "none" : (st.current ? "var(--accent)" : (st.ended_by === "clean shutdown" ? "var(--ok)" : "var(--caveat)"));
          const stTitle = tf("Stretch: {from} → {to} · {dur} · ended by {by}", {
            from: _chronoWhen(st.started_at), to: st.ended_at ? _chronoWhen(st.ended_at) : (st.current ? t("now") : t("unknown")),
            dur: st.seconds != null ? _chronoDur(st.seconds) : t("unknown"), by: st.ended_by || "—" });
          parts.push('<rect x="' + st.x + '" y="' + (s.y + 5) + '" width="' + st.w + '" height="' + (s.h - 8) + '" fill="' + col + '" '
            + (st.unknown ? 'stroke="var(--caveat)" stroke-dasharray="2 2" ' : '') + 'opacity="0.85" title="' + esc(stTitle) + '"/>');
        });
      });
      L.suspends.forEach((sp) => {
        const title = tf("Suspend (clock jump): {from} → {to}. The wall clock ran ahead of the monotonic clock; a sleep, a hibernation and a clock change leave the same record.", { from: _chronoWhen(sp.from), to: _chronoWhen(sp.to) });
        parts.push('<rect x="' + sp.x + '" y="' + (sp.y + 5) + '" width="' + sp.w + '" height="' + (sp.h - 8) + '" fill="url(#chrono-hatch)" title="' + esc(title) + '"/>');
      });
      // the release run's phases
      L.phases.forEach((ph) => {
        const col = ph.inflight ? "var(--accent)" : (ph.status === "measured" ? "var(--ok)" : (ph.status === "error" || ph.status === "refused" ? "var(--err)" : "var(--muted)"));
        const title = tf("Phase {name}: {status} · {from} → {to}", { name: ph.name, status: ph.status || "?",
          from: _chronoWhen(ph.started_at), to: ph.ended_at ? _chronoWhen(ph.ended_at) : t("in flight") });
        parts.push('<rect x="' + ph.x + '" y="' + (ph.y + 4) + '" width="' + ph.w + '" height="' + (ph.h - 6) + '" fill="' + col + '" opacity="0.8" '
          + (ph.inflight ? 'stroke="var(--accent)" stroke-dasharray="3 2" ' : '') + 'title="' + esc(title) + '"/>');
      });
      // events
      L.events.forEach((e) => {
        const labels = e.items.map((i) => i.label + " " + _chronoWhen(i.at)).join(" · ");
        const cy = e.y + e.h / 2 + 1;
        const fill = e.kind === "boot" ? "var(--ok)" : (e.kind.indexOf("end") === 0 ? "var(--caveat)" : "var(--accent)");
        parts.push('<circle cx="' + e.x + '" cy="' + cy + '" r="' + (e.count > 1 ? 5 : 3.5) + '" fill="' + fill + '" title="' + esc(labels) + '"/>');
        if (e.count > 1) parts.push('<text x="' + (e.x + 6) + '" y="' + (cy + 3) + '" fill="var(--muted)">' + e.count + '</text>');
      });
      // the bar, and now
      if (L.bar && L.bar.visible) {
        const label = L.bar.reached ? tf("{h} h reached", { h: L.bar.hours }) : tf("{h} h if this stretch holds", { h: L.bar.hours });
        parts.push('<line x1="' + L.bar.x + '" y1="0" x2="' + L.bar.x + '" y2="' + (H - 16) + '" stroke="var(--ok)" stroke-width="1.5" '
          + (L.bar.reached ? '' : 'stroke-dasharray="4 3" ') + 'title="' + esc(label) + '"/>');
        parts.push('<text x="' + (L.bar.x + 3) + '" y="10" fill="var(--ok)">' + esc(label) + '</text>');
      }
      if (L.nowVisible) parts.push('<line x1="' + L.nowX + '" y1="0" x2="' + L.nowX + '" y2="' + (H - 16) + '" stroke="var(--accent)" stroke-width="1" title="' + esc(t("now")) + '"/>');
      parts.push('</svg>');
      return parts.join("");
    }


    // Keyword-triage real run (Section 8, ruled 2026-07-20): start the background job, poll
    // status, render the run summary + a download link for the dated JSONL log. Mirrors
    // runP0Validation exactly (the page-size bench it also used to mirror was removed
    // 2026-07-31, Settings review ruling 6).
    // B5 (2026-07-24 Session B, ruled): the numeric limit/batch-size inputs are GONE --
    // one ON/OFF TOGGLE button now drives a PROGRESSIVE sweep across ALL head-scope
    // keywords, resumable across a cancel or an app restart via a persisted cursor
    // (src/ai_layer/triage_job.py:run_progressive_triage_job). The toggle always
    // re-checks the REAL job state before deciding start-vs-stop, so it can never drift
    // out of sync with a sweep left running from a previous page load.
    // --- Shared toggle chassis for the three AI-job progressive sweeps (keyword-triage,
    // source-tags, perception-extract) -- 2026-07-26 field-remarks items 1-3 fix. Mirrors
    // pollLangDetect/_paintLangDetectButton EXACTLY: NEVER holds btn.disabled for the
    // sweep's multi-hour duration (a held-disabled button both fades per app.css's
    // button[disabled]{opacity:.5} AND can't be re-clicked to Start/Stop mid-run) --
    // state is painted via btn.dataset.running instead, disabled is only ever set for
    // the brief instant of the START request itself. A per-job polling guard flag
    // (never a shared one) stops a second poll loop stacking on an existing one, the
    // same way _langDetectPolling does. No model input anywhere -- every run uses the
    // operator's active model (Settings -> AI), resolved server-side by active_model().
    const _aiSweepPolling = {};
    function _paintAiSweepButton(btnId, running) {
      const btn = $(btnId);
      if (!btn) return;
      // The ENGLISH label, for the i18n walker to translate and to translate again on every switch (row 361): the
      // button carries a translated title, which ooLive's marker would freeze, and the label is a plain key.
      btn.textContent = running ? "Stop sweep" : "Start sweep";
      btn.dataset.running = running ? "1" : "";
    }
    async function _pollAiSweep(job, btnId, statusEl, resultEl, renderFn) {
      if (_aiSweepPolling[job]) return;
      _aiSweepPolling[job] = true;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const set = (render) => ooLive(statusEl, render);   // row 361: the line follows a language switch
      let fails = 0;
      try {
        for (;;) {
          let s;
          // JOB-STATE-AS-TRUTH: a dropped status poll never reads as failure while it runs.
          try { s = await api(`/api/diagnostics/${job}/status`); fails = 0; }
          catch (e) {
            if (++fails > 30) { set(() => t("Lost contact with the job — see the task manager.")); break; }
            set(() => t("Connection hiccup — retrying…"));
            await new Promise((r) => setTimeout(r, Math.min(2000 * fails, 10000)));
            continue;
          }
          const st = s.state;
          if (st === "running") {
            _paintAiSweepButton(btnId, true);
            const detail = s.detail ? " · " + s.detail : "";
            set(() => t("Sweeping…") + detail);
            await new Promise((r) => setTimeout(r, 2000));
            continue;
          }
          _paintAiSweepButton(btnId, false);
          if (st === "done") {
            const res = s.result || {};
            set(() => res.complete ? t("Done — sweep complete.") : (res.paused_reason || t("Paused.")));
            renderFn(resultEl, s);
          } else if (st === "error") {
            set(() => t("Failed:") + " " + (s.error || ""));   // text, so never escaped
          } else if (st === "cancelled") {
            set(() => t("Cancelled — progress is saved."));
          } else {
            set(() => "");
          }
          break;
        }
      } finally { _aiSweepPolling[job] = false; }
    }
    async function _toggleAiSweep(job, btnId, statusEl, resultEl, renderFn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const btn = $(btnId);
      const set = (render) => ooLive(statusEl, render);   // row 361: the line follows a language switch
      if (btn && btn.dataset.running === "1") {
        // Currently running -> this click means STOP (mirrors runLangDetect exactly).
        try { await api(`/api/diagnostics/${job}/cancel`, { method: "POST" }); }
        catch (e) { /* idempotent -- a stale click while it's already stopping is fine */ }
        set(() => t("Pausing — progress is saved…"));
        _pollAiSweep(job, btnId, statusEl, resultEl, renderFn);
        return;
      }
      if (btn) btn.disabled = true; // brief, START-request-only -- never held across the sweep
      set(() => t("Starting…"));
      try {
        await api(`/api/diagnostics/${job}/run`, { method: "POST", body: JSON.stringify({}) });
        _paintAiSweepButton(btnId, true);
      } catch (e) {
        set(() => t("Could not start:") + " " + ((e && e.message) || ""));
      }
      if (btn) btn.disabled = false;
      _pollAiSweep(job, btnId, statusEl, resultEl, renderFn);
    }
    // Re-syncs a toggle button with the REAL job state (called when the AI Settings
    // subtab opens, so a sweep left running/paused from a previous page load shows
    // correctly instead of the static HTML default, and resumes polling if it is
    // still running -- the same "reflect reality on open" contract as
    // loadLangDetectCount).
    // A SAVED run rendered from its own log. The three sweeps' footers all carry their
    // totals at the TOP level (`**totals` spread beside state/batches_completed), and the
    // three renderers read them variously as `res.X` and `res.totals.X` -- so the footer is
    // handed back under both, and every value here comes from it. Nothing is invented:
    // `paused_reason` is deliberately NOT set, because each renderer turns any truthy value
    // there into the word "paused", which would relabel an errored or cancelled run.
    function _savedSweepAsResult(last) {
      const sum = (last && last.summary) || {};
      // THE FILE'S TOTALS WIN OVER THE FOOTER'S. A sweep resumes by appending to the same
      // log, and the footer is written by whichever invocation ended -- so an attempt that
      // did nothing (the backend was down) leaves `batches_completed: 0, verdicts_out: 0`
      // sitting under thousands of batches of real work. A field log had exactly that, and
      // reading the footer rendered "0 batches, 0 verdicts" for 6,208 logged batches: not a
      // missing number but a wrong one, which is worse, because it reads as a run that
      // found nothing. Zero is a legal value, so preferring the footer whenever it is
      // merely non-null is the same trap as defaulting an absent field to 0.
      const logged = (last && last.logged_totals) || {};
      const batches = (last && last.batches_logged) || 0;
      return Object.assign({}, sum, logged, {
        complete: sum.state === "done",
        batches_completed: Math.max(batches, sum.batches_completed || 0),
        totals: Object.assign({}, sum, logged),
      });
    }

    // What the saved state actually was. "in_progress" from a log we are only reading
    // because the job is NOT running means a run that never wrote its summary -- said
    // plainly rather than reused as if it were still going.
    function _savedSweepStateLine(last, t) {
      const st = ((last && last.summary) || {}).state || "in_progress";
      const words = {
        done: t("last saved run: complete"),
        cancelled: t("last saved run: stopped"),
        error: t("last saved run: ended on an error"),
        in_progress: t("last saved run: interrupted before it wrote a summary"),
      };
      // An ERROR footer over a log that DID work is the common resumable case: the last
      // attempt failed, the earlier ones did not. Saying only "ended on an error" beside
      // the file's real totals would read as a contradiction, so the sentence says which
      // of the two it is describing.
      let line = words[st] || words.in_progress;
      if (st !== "done" && ((last && last.batches_logged) || 0) > 0) {
        line = t("the last attempt on this log failed; the work already logged is kept");
      }
      return line + (last && last.filename ? " — " + last.filename : "");
    }

    async function _syncAiSweepToggle(job, btnId, statusEl, resultEl, renderFn) {
      let s;
      try { s = await api(`/api/diagnostics/${job}/status`); } catch (e) { return; }
      _paintAiSweepButton(btnId, s.state === "running");
      if (s.state === "running") { _pollAiSweep(job, btnId, statusEl, resultEl, renderFn); return; }
      // NOT running -- which is exactly when an operator comes looking for the results.
      // The job object lives only as long as the process while the log lives on disk, and
      // rendering only during a run meant the download links did not exist in the DOM at
      // the one moment they are wanted (field report 2026-08-13: "can't find the button").
      // `/last` reads the newest log and answers `available:false` honestly when there is
      // none, so an empty panel still means "no run", never "the run vanished".
      try {
        const last = await api(`/api/diagnostics/${job}/last`);
        if (!last || !last.available || !resultEl) return;
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
        renderFn(resultEl, { result: _savedSweepAsResult(last) }, () => _savedSweepStateLine(last, t));
      } catch (e) { /* a courtesy read; never block the toggle on it */ }
    }

    async function toggleKeywordTriage(btn) {
      await _toggleAiSweep("keyword-triage", "kt-toggle-btn", $("kt-status"), $("kt-result"), renderKeywordTriageResult);
    }

    // The three sweep result panels draw through ooLiveHtml (row 361), so a language switch redraws them from the
    // status they were given. `lead`, when given, renders the saved-run line drawn above the result.
    function _sweepResultDraw(out, lead, html) {
      if (!out) return;
      ooLiveHtml(out, () => (lead ? '<div class="muted">' + esc(lead()) + "</div>" : "") + html());
    }
    function renderKeywordTriageResult(out, status, lead) {
      _sweepResultDraw(out, lead, () => _keywordTriageHtml(status));
    }
    function _keywordTriageHtml(status) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const res = (status && status.result) || {};
      const label = res.complete ? t("sweep complete") : (res.paused_reason ? t("paused") : "");
      return (label ? esc(label) + " — " : "") + esc(res.batches_completed || 0) + " batches, "
        + esc((res.totals && res.totals.verdicts_out) || 0)
        + " verdicts, canaries " + (res.canary_ok_overall === false ? "FAILED" : "ok")
        + '<div style="margin-top:4px"><a href="/api/diagnostics/keyword-triage/download" target="_blank">'
        + t("Download report (.json)").replace(".json", ".jsonl") + "</a>"
        // The raw log is the evidence; the PROPOSAL is what a human can actually judge --
        // junk verdicts grouped per language, with the counts behind each term. Neither
        // applies anything: a stoplist entry only ever changes through a reviewed commit.
        + ' &middot; <a href="/api/diagnostics/keyword-triage/proposal?download=1" target="_blank">'
        + esc(t("Download the stoplist proposal (.json)")) + "</a></div>";
    }

    async function syncKeywordTriageToggle() {
      await _syncAiSweepToggle("keyword-triage", "kt-toggle-btn", $("kt-status"), $("kt-result"), renderKeywordTriageResult);
    }

    // Source-tag assignment progressive sweep (design entry + GO ruling, maintainer
    // 2026-07-20; B5 2026-07-24 Session B): the same toggle chassis as keyword triage above.
    async function toggleSourceTags(btn) {
      await _toggleAiSweep("source-tags", "st-toggle-btn", $("st-status"), $("st-result"), renderSourceTagsResult);
    }

    function renderSourceTagsResult(out, status, lead) {
      _sweepResultDraw(out, lead, () => _sourceTagsHtml(status));
    }
    function _sourceTagsHtml(status) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const res = (status && status.result) || {};
      const totals = res.totals || {};
      const label = res.complete ? t("sweep complete") : (res.paused_reason ? t("paused") : "");
      // 2026-07-26 field-remarks item 6: totals.missing (closed-vocabulary rejections)
      // and totals.parse_failures were computed but never rendered -- real work was
      // silently happening while the panel looked like it was doing nothing.
      return (label ? esc(label) + " — " : "") + esc(res.batches_completed || 0) + " batches, "
        + esc(totals.assigned_count || 0) + " tagged, "
        + esc(totals.none_count || 0) + " none, " + esc(res.skipped_evidence_floor || 0)
        + " skipped (evidence floor), " + esc(totals.missing || 0) + " rejected (not in your tag vocabulary), "
        + esc(totals.parse_failures || 0) + " unparsable replies, canaries "
        + (res.canary_ok_overall === false ? "FAILED" : "ok")
        + '<div style="margin-top:4px"><a href="/api/diagnostics/source-tags/download" target="_blank">'
        + t("Download report (.json)").replace(".json", ".jsonl") + "</a> — "
        + esc(t("proposed tags are logged only, never applied to Source.tags")) + "</div>";
    }

    async function syncSourceTagsToggle() {
      await _syncAiSweepToggle("source-tags", "st-toggle-btn", $("st-status"), $("st-result"), renderSourceTagsResult);
    }

    // Who/where/when PERCEPTION EXTRACTION (B6, 2026-07-24 Session B). Two parts:
    // (1) a bounded, synchronous run of the S6.5 perception-eval harness against the
    // ACTIVE model -- the gate evidence the extraction sweep below reads (mirrors
    // runIrEval's "bounded read-only eval" posture, not a background job -- it is a
    // SINGLE await, never a poll loop, so briefly disabling the button for its
    // duration is correct double-click-guard UX, not the toggle buttons' held-disabled
    // bug; checked per the 2026-07-26 field-remarks "worth a quick check" note and
    // confirmed NOT the same issue); (2) the progressive extraction sweep itself --
    // same shared toggle chassis as toggleKeywordTriage/toggleSourceTags above.
    async function runPerceptionEvalLive(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("pel-status"); const out = $("pel-result");
      if (btn) btn.disabled = true;
      ooLive(el, () => t("Running…"));
      try {
        const res = await api("/api/diagnostics/perception-eval-live", { method: "POST", body: JSON.stringify({}) });
        ooLive(el, () => "");
        renderPerceptionEvalResult(out, res);
        loadPerceptionGate();
      } catch (e) {
        ooLive(el, () => t("Could not run:") + " " + ((e && e.message) || ""));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function renderPerceptionEvalResult(out, res) {
      if (!out) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!res || res.status !== "ok") {
        ooLive(out, () => t("unavailable") + (res && res.detail ? " — " + res.detail : ""));
        return;
      }
      const r = res.report || {};
      ooLive(out, () => t("model") + " " + (res.model || "?") + " " + t("on") + " " + (res.backend || "?")
        + " — " + (r.n_cases || 0) + " " + t("gold cases scored."));
    }

    // The language gate (B6): which languages cleared the last live perception-eval
    // run, and why not for the rest. Read-only, cheap (pure over the last saved
    // report) -- the standing "gate bites" ruling: the toggle UI shows which strata
    // are active and why, even before the toggle is ever clicked.
    async function loadPerceptionGate() {
      const out = $("pe-gate-result"); if (!out) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const g = await api("/api/diagnostics/perception-extract/gate");
        // Row 361: drawn through ooLiveHtml, so a language switch redraws it from this reading.
        ooLiveHtml(out, () => _perceptionGateHtml(g, t));
        _paintPerceptionLangToggles(g);
      } catch (e) { ooLiveHtml(out, () => ""); }
    }
    function _perceptionGateHtml(g, t) {
      // TRI-STATE (2026-07-29): true = evaluated + cleared, false = evaluated + FAILED,
      // null = NO harness evidence. "unmeasured" is never folded into either of the
      // other two — an absence of measurement is not a verdict.
      const keys = Object.keys(g).filter((l) => g[l]);
      const active = keys.filter((l) => g[l].active === true).sort();
      const disabled = keys.filter((l) => g[l].active === false).sort();
      const unmeasured = keys.filter((l) => g[l].active == null).sort();
      // PER-FIELD (E-S3, 2026-08-01): a language cleared for `where` alone is
      // ACTIVE, but storing `who` there is still refused — so the field states are
      // shown beside the language, or "active" over-reads as "active for everything".
      const fieldBits = (l) => {
        const f = g[l].fields; if (!f) return "";
        const on = Object.keys(f).filter((k) => f[k] && f[k].active === true);
        const off = Object.keys(f).filter((k) => f[k] && f[k].active === false);
        const un = Object.keys(f).filter((k) => f[k] && f[k].active == null);
        return " [" + [
          on.length ? t("stores") + " " + on.join("/") : "",
          off.length ? t("gated") + " " + off.join("/") : "",
          un.length ? t("unmeasured") + " " + un.join("/") : "",
        ].filter(Boolean).map(esc).join(" · ") + "]";
      };
      const detail = (l) => esc(l) + fieldBits(l) + " (" + esc(g[l].reason || "") + ")";
      // Active languages show their reason too — that is what makes "cleared on 1
      // synthetic case — low statistical power" visible rather than implied.
      // R704: the rates below belong to ONE model; name it beside them.
      const first = keys.length ? g[keys[0]] : null;
      let html = (first && first.measured_model)
        ? "<b>" + esc(t("Measured on model:")) + "</b> " + esc(first.measured_model) + "<br>"
        : "";
      html += "<b>" + t("Active languages:") + "</b> "
        + (active.length ? active.map(detail).join("; ") : t("none yet — run the harness above"));
      if (disabled.length) {
        html += "<br><b>" + t("Disabled:") + "</b> " + disabled.map(detail).join("; ");
      }
      if (unmeasured.length) {
        html += "<br><b>" + t("Unmeasured (no harness evidence):") + "</b> "
          + unmeasured.map(detail).join("; ");
      }
      return html;
    }

    // ONE SWITCH PER LANGUAGE (Q1144 = a, S05-08 S6). A cleared language can be
    // switched off; a failed or unmeasured one is shown with its switch DISABLED and
    // its reason, because the measurement decides where extraction may run and the
    // switch can only take a language back out. The server enforces the same thing
    // (apply_operator_off never licenses a language), so this is presentation, never
    // the guard. The eval's n and the checks it applied sit on each switch.
    function _paintPerceptionLangToggles(g) {
      const box = $("pe-lang-toggles"); if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // ONE delegated listener, bound once: a language switch redraws the switches (row 361), and listeners bound to
      // the old inputs would go with them.
      if (!box.dataset.peBound) {
        box.dataset.peBound = "1";
        box.addEventListener("change", (ev) => {
          if (ev.target && ev.target.matches && ev.target.matches("input[data-pe-lang]")) _savePerceptionLangs(box);
        });
      }
      ooLiveHtml(box, () => _perceptionLangTogglesHtml(g, t));
    }
    function _perceptionLangTogglesHtml(g, t) {
      const langs = Object.keys(g || {}).filter((l) => g[l]).sort();
      if (!langs.length) return "";
      const name = (l) => (typeof ooLangName === "function" ? ooLangName(l) : l);
      const rows = langs.map((l) => {
        const e = g[l];
        const measured = ("measured_active" in e) ? e.measured_active : e.active;
        const cleared = measured === true;
        const on = cleared && !e.switched_off;
        const n = (e.n_cases == null) ? "?" : String(e.n_cases);
        const numbers = _tfn("n = {n} case(s)", { n: n })
          + ((e.checks && e.checks.length) ? " · " + e.checks.join("; ") : "");
        // R704: numbers measured on ANOTHER model license nothing for this one, and
        // the row says so rather than reading as "never measured" in general.
        const why = cleared ? "" : " — " + (e.model_matches === false && e.measured_model
          ? t("refused: measured on {model}, not on the model that would extract").replace("{model}", () => e.measured_model)
          : measured === false
            ? t("refused: the harness failed this language")
            : t("refused: never measured"));
        return '<label class="row" style="gap:6px;align-items:center" title="' + esc(ooSaidText(e, "reason")) + '">'
          + '<input type="checkbox" data-pe-lang="' + esc(l) + '"' + (on ? " checked" : "")
          + (cleared ? "" : " disabled") + "> <span>" + esc(name(l)) + " <span class=\"muted\">("
          + esc(numbers) + ")</span>" + esc(why) + "</span></label>";
      });
      return "<b>" + esc(t("Extract in these languages:")) + "</b>" + rows.join("");
    }

    async function _savePerceptionLangs(box) {
      // Only CLEARED languages can be in the list: a disabled checkbox is never read.
      const off = [...box.querySelectorAll("input[data-pe-lang]:not([disabled])")]
        .filter((cb) => !cb.checked).map((cb) => cb.dataset.peLang);
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify({perception_languages_off: off})});
      } catch (e) { /* the next paint re-reads the server's truth */ }
      loadPerceptionGate();
    }

    // ---- THE BACKGROUND-AI MASTER TOGGLE (2026-08-01 ruling 12a) ---------- //
    // One coordinated lane over the sweeps the operator enables, instead of three
    // toggles that would queue behind each other on a single-generation backend.
    // Follows the langdetect/sweep chassis: NEVER holds btn.disabled across a
    // multi-hour run (a disabled button cannot be clicked to stop it) — state is
    // painted from data-running, and the poll is independent of the click.
    let _aicPolling = false;
    function _paintAiCoordinator(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const btn = $("aic-toggle-btn"), out = $("aic-status"), hw = $("aic-hw");
      if (!btn) return;
      const running = (st && st.state) === "running";
      btn.dataset.running = running ? "1" : "0";
      // Row 361: the button, the status line and the hardware note draw through ooLive, so a switch redraws them.
      ooLive(btn, () => running ? t("Pause background AI") : t("Start background AI"));
      ooLiveHtml(out, () => _aiCoordinatorStatusHtml(st, running, t));
      // The hardware verdict is a DEFAULT, never a block: it explains why the master
      // starts where it does, and the operator's override still turns it on.
      if (hw && st && st.hardware_default) {
        ooLive(hw, () => st.hardware_default.default_on
          ? "" : t("This machine is below the local-inference practicality line ({r}) — background AI is off by default here. You can still start it.")
                   .replace("{r}", () => String(st.hardware_default.reason || "")));
      }
    }
    function _aiCoordinatorStatusHtml(st, running, t) {
      const held = st && st.user_batch && st.user_batch.held;
      const parts = [];
      // The job's state is one of a closed list (src/jobs/background.py: idle | running | done | cancelled | error), printed
      // through t() word by word so a literal t("...") reaches the string scan; a word outside the list prints as sent.
      const stateWord = { done: t("done"), cancelled: t("cancelled"), error: t("error") };
      // While a user's batch holds the model the worker's own line reads "paused — <who> is running" in English only, and the
      // pill below says the same in the page's language, so the line is left out then rather than printed twice.
      // Any other line is the worker's: its keyed frame (detail_i18n / detail_vars) is how it reaches the page's language.
      if (running) {
        if (!held) parts.push(esc(st.detail ? _framedText(st.detail, st.detail_i18n, st.detail_vars, t) : t("running")));
      } else if (st && st.state && st.state !== "idle") {
        parts.push(esc(Object.prototype.hasOwnProperty.call(stateWord, st.state) ? stateWord[st.state] : st.state));
      }
      // The pause is stated, never left looking like a stall (ruling 13).
      if (held) parts.push('<span class="pill warn">' + esc(t("paused — your batch is running")) + "</span>");
      return parts.join(" · ");
    }
    async function _pollAiCoordinator() {
      if (_aicPolling) return;
      _aicPolling = true;
      try {
        for (;;) {
          const st = await api("/api/diagnostics/ai-coordinator/status");
          _paintAiCoordinator(st);
          if (st.state !== "running") break;
          await new Promise(r => setTimeout(r, 4000));
        }
      } catch (e) { /* a poll failure must never wedge the button */ }
      finally { _aicPolling = false; }
    }
    async function toggleAiCoordinator(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const on = btn && btn.dataset.running === "1";
      try {
        if (on) await api("/api/diagnostics/ai-coordinator/cancel", {method: "POST"});
        else await api("/api/diagnostics/ai-coordinator/run", {method: "POST"});
      } catch (e) {
        toast(_apiErrorMessage ? _apiErrorMessage(e) : (e && e.message) || String(e), "err");
      }
      _pollAiCoordinator();
    }
    // The per-sweep membership checkboxes: the master coordinates them, it never
    // hides them — the operator can always see and change which sweeps are included.
    // The three COORDINATED sweeps share one settings prefix; language detection is
    // background AI too (the operator's own list says "tags, language...") but it is
    // NOT a coordinator member -- it is its own ride-along with its own flag. Wiring
    // its checkbox to a non-existent ai_sweep_langdetect would have produced a control
    // that saves nothing and reads back unchecked forever, which is worse than not
    // offering it.
    const AI_SWEEP_KEYS = ["keyword_triage", "source_tags", "perception_extract",
      "keyword_translation", "article_titles"];
    async function saveAiSweepMembership() {
      const body = {};
      AI_SWEEP_KEYS.forEach(k => {
        const el = $("aic-m-" + k);
        if (el) body["ai_sweep_" + k] = !!el.checked;
      });
      const ld = $("aic-m-langdetect");
      if (ld) body.ai_langdetect_auto = !!ld.checked;
      try { await api("/api/settings", {method: "PUT", body: JSON.stringify(body)}); }
      catch (e) { toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err"); }
    }
    async function syncAiCoordinator() {
      try {
        const st = await api("/api/diagnostics/ai-coordinator/status");
        _paintAiCoordinator(st);
        if (st.state === "running") _pollAiCoordinator();
      } catch (e) { /* absent backend: leave the panel at its default text */ }
      try {
        const s = await api("/api/settings");
        AI_SWEEP_KEYS.forEach(k => {
          const el = $("aic-m-" + k);
          if (el) el.checked = !!s["ai_sweep_" + k];
        });
        const ld = $("aic-m-langdetect");
        if (ld) ld.checked = !!s.ai_langdetect_auto;
      } catch (e) { /* settings unavailable: the checkboxes stay as rendered */ }
    }

    async function togglePerceptionExtract(btn) {
      await _toggleAiSweep("perception-extract", "pe-toggle-btn", $("pe-status"), $("pe-result"), renderPerceptionExtractResult);
    }

    function renderPerceptionExtractResult(out, status, lead) {
      _sweepResultDraw(out, lead, () => _perceptionExtractHtml(status));
    }
    function _perceptionExtractHtml(status) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const res = (status && status.result) || {};
      const totals = res.totals || {};
      const label = res.complete ? t("sweep complete") : (res.paused_reason ? t("paused") : "");
      return (label ? esc(label) + " — " : "") + esc(res.batches_completed || 0) + " batches, "
        + esc(totals.stored || 0) + " articles extracted (" + esc(totals.who || 0) + " who, "
        + esc(totals.where || 0) + " where, " + esc(totals.when || 0) + " when), "
        + esc(totals.gated || 0) + " gated, " + esc(totals.skipped_existing || 0) + " already done"
        + '<div style="margin-top:4px"><a href="/api/diagnostics/perception-extract/download" target="_blank">'
        + t("Download report (.json)").replace(".json", ".jsonl") + "</a></div>";
    }

    async function syncPerceptionExtractToggle() {
      await _syncAiSweepToggle("perception-extract", "pe-toggle-btn", $("pe-status"), $("pe-result"), renderPerceptionExtractResult);
    }

    // ----------------------------------------------------------------------- //
    //  Details — what the background AI has been doing (maintainer ask 2026-08-09)
    // ----------------------------------------------------------------------- //
    // FOLDED MEANS NOT FETCHED, and the poll lives and dies with the disclosure: a
    // details panel nobody has opened must not cost a request every few seconds.
    let _aiActivityTimer = null;

    function onAiActivityToggle(el) {
      if (el && el.open) {
        loadAiActivity();
        if (!_aiActivityTimer) _aiActivityTimer = setInterval(loadAiActivity, 5000);
      } else if (_aiActivityTimer) {
        clearInterval(_aiActivityTimer);
        _aiActivityTimer = null;
      }
    }

    // Two rates per sweep, never one. They diverge by the duty cycle -- the sweeps take
    // turns in the coordinator's lane -- so the model's own speed and what the corpus
    // actually gains are different numbers, and either alone tells a different story.
    function _aiRateLine(r, unit) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!r || r.measurable !== true) {
        return `<div class="muted">${esc(t("Rate:"))} ${(r && r.reason) ? ooSaidHtml(r, "reason") : esc(t("not measurable yet"))}</div>`;
      }
      const w = r.while_working_per_hour, c = r.wall_clock_per_hour;
      if (w === null && c === null) {
        return `<div class="muted">${esc(t("Too little time observed to state a rate yet."))}</div>`;
      }
      return `<div>` +
        `<strong>${esc(String(w === null ? "—" : w))}</strong> ${esc(unit)}/h ` +
        `<span class="muted">${esc(t("while working"))}</span> · ` +
        `<strong>${esc(String(c === null ? "—" : c))}</strong> ${esc(unit)}/h ` +
        `<span class="muted">${esc(t("wall clock"))}</span>` +
        ` <span class="muted">(n=${esc(String(r.batches))} ${esc(t("batches"))})</span></div>`;
    }

    // Row 322: what the AI check did not run, in the reader's language. The report names each entry in English
    // (src/monitoring/ai_check.py SEPARATE_RUNS / NEEDS_A_HUMAN) with a stable id; a known id is worded here, and an entry
    // this build does not know is shown as the report sent it. The ids use underscores and stay unquoted keys,
    // because a quoted dash form reads to scripts/route_callers.py as a ${job} value and claims the bench last route.
    const _AI_NOT_RUN_WORDS = {
      model_bench: ["Model bench",
        "It runs the frozen input set through the model task by task and is resumable, because it takes tens of minutes. A quick check is minutes, so the two are one button with a choice rather than two buttons.",
        "the same button, with “bench the model” ticked"],
      anchor_grading: ["Anchor grading",
        "Triage anchor accuracy is measured against verdicts a person graded. Nothing here can supply those: two models agreeing is not either being right, and a model asked to grade itself measures nothing at all. Every other metric in this report is measured without you; this one is reported as unmeasured until a sitting exists.",
        "Settings → Advanced → AI diagnostics → grade a sitting"],
    };
    function _aiNotRunHereLine(n, t) {
      const known = n && Object.prototype.hasOwnProperty.call(_AI_NOT_RUN_WORDS, n.id) ? _AI_NOT_RUN_WORDS[n.id] : null;
      const [name, why, where] = known ? known.map((s) => t(s)) : [(n || {}).name, (n || {}).why, (n || {}).where];
      return `${esc(name || "")} — ${esc(why || "")} (${esc(where || "")})`;
    }

    // Row 322: the activity feed's notes and the triage verdicts in the reader's language. The feed keeps its English
    // ``note``/``latest_note`` as the record and adds a code (src/ai_layer/activity.py); a known code is worded here, and a
    // note with no code, or a code this build does not know, is shown as sent. The verdict is the closed set junk | content |
    // unsure (src/ai_layer/triage.py VERDICTS); any other token is shown as sent.
    function _aiSweepNote(s, t, tf) {
      const code = s && s.note_code, v = (s && s.note_vars) || {};
      if (code === "no-run-log") return t("No run log yet: this sweep has not run on this machine.");
      if (code === "not-run") return t("This sweep has not run on this machine.");
      const hasLang = typeof v.lang === "string" && v.lang !== "";  // no target language: the English record, as sent
      if (code === "translation-progress" && hasLang && v.unit === "keywords")
        return tf("Translating into {lang}. Keywords walked this pass: {n}.", { lang: String(v.lang), n: String(v.n) });
      if (code === "translation-progress" && hasLang && v.unit === "articles")
        return tf("Translating into {lang}. Articles walked this pass: {n}.", { lang: String(v.lang), n: String(v.n) });
      return String((s && s.note) || "");
    }
    function _aiLatestNote(s, t) {
      const code = s && s.latest_note_code;
      if (code === "perception-stored")
        return t("The extracted names, places and dates are stored as AI-layer candidates rather than written to the log, so they are read from the corpus below.");
      if (code === "translation-stored")
        return t("Its answers are stored as tentative (≈) translations, never in the keyword index; the keyword and search surfaces show them where they apply.");
      return String((s && s.latest_note) || "");
    }
    // Row 326: the verdict keys carry their label. A bare "junk" / "content" / "unsure" key would also translate a
    // KEYWORD whose text is that word, wherever the page shows one, and so alter the user's data on screen.
    function _aiTriageVerdictWords(v, t) {
      if (v === "junk") return t("Verdict: junk");
      if (v === "content") return t("Verdict: content");
      if (v === "unsure") return t("Verdict: unsure");
      return String(v);
    }

    // Row 326: the sweep state's counters and the stored kinds, in the reader's language. The names are the sweeps' own
    // (triage_job.py, source_tags_job.py, perception_extract_job.py totals; translation_sweep.py's _bump keys, shared by
    // its keyword and title sweeps, so worded without a unit; activity.py AI_KINDS); a counter or kind this
    // build does not know is shown as sent, as code. A nested counter (field_gated: per field) is spelled out, never
    // printed as an object.
    const _AI_TOTALS_WORDS = {
      keywords_in: "Keywords sent", verdicts_out: "Verdicts returned", parse_failures: "Answers that did not parse",
      missing: "Items with no answer", sources_in: "Sources sent", assigned_count: "Sources given a tag",
      none_count: "Sources with no tag", attempted: "Articles attempted", skipped_existing: "Articles already extracted",
      gated: "Articles not run (language not cleared, or no text)", stored: "Articles extracted",
      who: "Names stored", where: "Places stored", when: "Dates stored",
      field_gated: "Articles with a field discarded (language not cleared)",
      hidden: "Skipped: hidden keyword", no_language: "Skipped: language unknown",
      same_language: "Skipped: already in the target language", verified: "Skipped: a verified translation exists",
      already_tentative: "Skipped: a tentative translation exists", model_error: "Model errors",
      added: "Translations added", no_usable_answer: "No usable answer", untitled: "Skipped: no title",
      already_done: "Skipped: already translated",
    };
    const _AI_FIELD_WORDS = { who: "Names: {n}", where: "Places: {n}", when: "Dates: {n}" };
    const _AI_KIND_WORDS = {
      language: "Languages detected", "ai-who": "Names (AI)", "ai-place": "Places (AI)", "ai-date": "Dates (AI)",
    };
    const _aiOwn = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
    function _aiTotalsBit(k, v, t, tf) {
      const name = _aiOwn(_AI_TOTALS_WORDS, k) ? esc(t(_AI_TOTALS_WORDS[k])) : `<code dir="ltr">${esc(k)}</code>`;
      if (v && typeof v === "object") {
        const parts = Object.keys(v).map((f) => _aiOwn(_AI_FIELD_WORDS, f)
          ? esc(tf(_AI_FIELD_WORDS[f], { n: String(v[f]) }))
          : `<code dir="ltr">${esc(f)}</code> ${esc(String(v[f]))}`);
        return `${name} (${parts.join(", ")})`;
      }
      return `${name} ${esc(String(v))}`;
    }
    function _aiKindHtml(kind, t) {
      return _aiOwn(_AI_KIND_WORDS, kind) ? esc(t(_AI_KIND_WORDS[kind])) : `<code dir="ltr">${esc(kind)}</code>`;
    }
    const _AI_COORDINATOR_IDLE_NOTE = "While the background lane is driving a sweep, that sweep's own job status reads idle — the lane runs members directly rather than through their registered jobs. The figures here come from the sweeps' logs, so they stay true either way.";
    function _aiCoordinatorNote(c, t) {
      if (c && c.note_code === "lane-runs-members-directly") return t(_AI_COORDINATOR_IDLE_NOTE);
      return String((c && c.note) || "");
    }

    async function loadAiActivity() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("ai-activity-body");
      if (!host) return;
      let r;
      try { r = await api("/api/diagnostics/ai-activity"); }
      catch (e) {
        ooLiveHtml(host, () => `<p class="muted">${esc(t("Could not read the AI activity feed."))}</p>`);
        return;
      }
      // Row 361: drawn through ooLiveHtml, so a language switch redraws the feed from this reading.
      ooLiveHtml(host, () => _aiActivityHtml(r));
    }
    function _aiActivityHtml(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const sweeps = (r.sweeps || []).map((s) => {
        const rows = [`<div style="font-weight:600;margin-top:8px">${esc(s.label ? t(s.label) : (s.key || ""))}</div>`];
        if (s.note) rows.push(`<div class="muted">${esc(_aiSweepNote(s, t, tf))}</div>`);
        rows.push(_aiRateLine(s.rates, s.unit ? t(s.unit) : t("items")));
        const st = s.state || {};
        const totals = st.totals || {};
        const bits = Object.keys(totals).map((k) => _aiTotalsBit(k, totals[k], t, tf));
        if (st.batches_completed !== undefined) {
          bits.unshift(`${esc(t("batches"))} ${esc(String(st.batches_completed))}`);
        }
        if (bits.length) rows.push(`<div class="muted">${bits.join(" · ")}</div>`);
        if ((s.latest || []).length) {
          const items = s.latest.slice(0, 12).map((x) =>
            `<span class="pill"><span translate="no">${esc(x.term || x.domain || "")}</span>` +
            (x.verdict ? ` · ${esc(_aiTriageVerdictWords(x.verdict, t))}` : "") +
            (Array.isArray(x.tags) && x.tags.length ? ` · ${esc(x.tags.join(", "))}` : "") +
            `</span>`).join(" ");
          rows.push(`<div style="margin-top:4px">${items}</div>`);
        } else if (s.latest_note) {
          // An empty list would read as "it found nothing", which is a different claim.
          rows.push(`<div class="muted">${esc(_aiLatestNote(s, t))}</div>`);
        }
        return rows.join("");
      }).join("");

      let stored = "";
      const sd = r.stored || {};
      if (sd.available === true) {
        // The TOTAL is over the STORED rows only, because those share one unit. Summing
        // keywords/h with sources/h with articles/h would put three different things
        // under one label -- so the per-sweep rates above stay in their own units.
        let total = 0, any = false;
        const kinds = (sd.kinds || []).map((k) => {
          if (typeof k.per_hour === "number") { total += k.per_hour; any = true; }
          const latest = (k.latest || []).slice(0, 8)
            .map((x) => `<span class="pill" translate="no">${esc(x.term || "")}</span>`).join(" ");
          return `<div style="margin-top:6px"><strong>${_aiKindHtml(k.kind, t)}</strong> · ` +
            `${esc(t("total"))} ${esc(String(k.total))} · ` +
            `${esc(t("in the last"))} ${esc(String(sd.window_hours))}h: ${esc(String(k.in_window))}` +
            (typeof k.per_hour === "number" ? ` · <strong>${esc(String(k.per_hour))}</strong>/h` : "") +
            `</div>` + (latest ? `<div style="margin-top:2px">${latest}</div>` : "");
        }).join("");
        stored =
          `<div style="font-weight:600;margin-top:10px">${esc(t("Stored by the AI layer"))}</div>` +
          kinds +
          (any ? `<div style="margin-top:6px"><strong>${esc(String(Math.round(total * 10) / 10))}</strong> ` +
                 `${esc(t("AI-layer rows per hour, all categories"))}</div>` : "") +
          `<div class="card-caveat" style="margin-top:4px">${ooSaidHtml(sd, "caveat")}</div>`;
      } else if (sd.reason) {
        stored = `<div class="muted" style="margin-top:8px">${ooSaidHtml(sd, "reason")}</div>`;
      }

      const coord = (r.coordinator || {}).note
        ? `<div class="muted" style="margin-top:8px">${esc(_aiCoordinatorNote(r.coordinator, t))}</div>` : "";
      return sweeps + stored + coord +
        `<div class="card-caveat" style="margin-top:8px">${ooSaidHtml(r, "caveat")}</div>`;
    }

    // IR retrieval-eval over a human-judged gold set (keyword-engine P3): open the
    // /api/diagnostics/ir-eval report for a gold-set FILE — score the live search at the
    // current BM25F default, or (both weight boxes filled) A/B two (title,body) weight
    // sets via the conflation delta. Measure-before-trust; metrics only, no score. The
    // endpoint 400s on a missing/malformed gold set or half-specified weights.
    function runIrEval() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const path = (($("ir-eval-path") && $("ir-eval-path").value) || "").trim();
      if (!path) {
        if (typeof toast === "function") toast(t("Enter the gold-set file path first."));
        return;
      }
      const wa = (($("ir-eval-wa") && $("ir-eval-wa").value) || "").trim();
      const wb = (($("ir-eval-wb") && $("ir-eval-wb").value) || "").trim();
      const p = new URLSearchParams({gold_path: path});
      if (wa && wb) { p.set("weights_a", wa); p.set("weights_b", wb); }
      window.open("/api/diagnostics/ir-eval?" + p.toString(), "_blank");
    }

    // S5.4: surface the lemma-conflation PREVIEW visibly in the Diagnostics panel (it was
    // only reachable by downloading the engine-report JSON). Shows what OO_FAMILY_LEMMA
    // (default OFF) would merge among the top keywords + the would-merge counts, with the
    // _MISLEMMA_DENYLIST affordance. Reviews the decision, never flips it. Un-keyed English
    // (matches the diagnostics panel); browser-unverified per fork-3.
    async function loadLemmaPreview(btn) {
      const host = $("lemma-preview-body"); if (!host) return;
      if (btn) btn.disabled = true;
      host.innerHTML = `<div class="muted">Loading…</div>`;
      try {
        const d = await api("/api/diagnostics/lemma-preview");
        if (!d.available) {
          host.innerHTML = `<div class="hint muted">${esc(d.method || "Lemmatization preview unavailable (simplemma not installed).")}</div>`;
        } else {
          const overlapLabel = { plural_rule: "already via plural rule", mixed: "mixed", lemma_only: "lemma-only (true delta)" };
          const rows = (d.examples || []).map((c) => {
            const ov = c.plural_overlap || "";
            const ovTag = ov ? ` <span class="muted" style="font-size:11px">(${esc(overlapLabel[ov] || ov)})</span>` : "";
            return `<tr><td><b>${esc(c.lemma)}</b> <span class="muted">${ooLangCell(c.language, {empty: "?"})}</span>${ovTag}</td>`
              + `<td>${(c.members || []).map(esc).join(", ")}</td>`
              + `<td style="text-align:right;font-variant-numeric:tabular-nums">${c.n}</td></tr>`;
          }).join("");
          const state = d.enabled ? "ON (default)" : "OFF";
          const bpo = d.by_plural_overlap || {};
          const overlapNote = (bpo.lemma_only !== undefined)
            ? ` Of these, <b>${bpo.lemma_only || 0}</b> are lemma-only (the true delta — verb forms/irregulars), `
              + `<b>${bpo.plural_rule || 0}</b> the plural rule already covers, and <b>${bpo.mixed || 0}</b> are mixed.`
            : "";
          host.innerHTML =
            `<div class="hint muted" style="margin-top:4px">OO_FAMILY_LEMMA is currently <b>${esc(state)}</b>. `
            + `Scanned top ${d.scanned_top_n} keywords → <b>${d.candidate_groups}</b> candidate merge groups, `
            + `<b>${d.keywords_that_would_merge}</b> keywords merge.${overlapNote} Review for precision; `
            + `a WRONG merge is a note for the _MISLEMMA_DENYLIST, or set OO_FAMILY_LEMMA=0 to opt out. ${ooSaidHtml(d, "method")}</div>`
            + (rows
              ? `<table class="data" style="margin-top:6px"><thead><tr><th>Lemma</th><th>Merges</th><th style="text-align:right">n</th></tr></thead><tbody>${rows}</tbody></table>`
              : `<div class="muted" style="margin-top:6px">No candidate merges among the top keywords.</div>`);
        }
      } catch (e) { host.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      if (btn) btn.disabled = false;
    }

    // S5.3: the IR gold-set BUILDER. Samples real corpus queries (top keywords; search
    // history is not stored, so nothing is invented), lets the maintainer grade each live
    // result 0/1/2 with keyboard speed, and writes the EXACT ir_eval gold-set file the run
    // above scores — closing the measure-before-trust loop for OO_FAMILY_LEMMA + BM25F.
    // Un-keyed English (matches this diagnostics panel). Browser-unverified per fork-3.
    let _gbQueries = null;
    async function goldBuilderLoad(btn) {
      // The button's labels are written as the ENGLISH key for the i18n walker to translate, and to translate again on a
      // switch (row 361): the button carries a translated title, which ooLive's marker would freeze.
      const body = $("gold-builder-body"); if (!body) return;
      if (btn) { btn.disabled = true; btn.textContent = "Loading…"; }
      try {
        const d = await api("/api/diagnostics/gold-builder/sample?n_queries=15&per_query=10");
        _gbQueries = (d.queries || []).map((q) => ({ ...q, relevances: {} }));
        _gbRenderBuilder(d.note, d.grading);
      } catch (e) { body.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      if (btn) { btn.disabled = false; btn.textContent = "Build an IR gold set (grade queries 0/1/2)"; }
    }
    function _gbRenderBuilder(note, grading) {
      const body = $("gold-builder-body"); if (!body) return;
      const blocks = (_gbQueries || []).map((q, qi) => {
        const rows = (q.results || []).map((r) => {
          const cur = q.relevances[r.article_id];
          const btns = [0, 1, 2].map((g) =>
            `<button class="tiny${cur === g ? " active" : ""}" data-g="${g}" data-on-click="goldBuilderGrade(${qi},${r.article_id},${g})">${g}</button>`).join("");
          return `<div class="gb-row" tabindex="0" data-q="${qi}" data-a="${r.article_id}" data-on-keydown="goldBuilderKey(event,${qi},${r.article_id})" style="display:flex;gap:8px;align-items:center;padding:2px 0">`
            + `<span style="min-width:70px">${btns}</span>`
            + `<a href="/api/articles/${r.article_id}/view" target="_blank" rel="noopener" title="offline stored copy">${esc(r.title || ("#" + r.article_id))}</a>`
            + `<span class="muted" style="font-size:11px">${esc(r.source || "")}${r.language ? " · " + ooLangCell(r.language) : ""}</span></div>`;
        }).join("");
        return `<div class="an-panel" style="margin-top:8px"><b>${esc(q.query)}</b> `
          + `<span class="muted">(${ooLangCell(q.language)} · ${esc(q.axis)})</span>`
          + (rows || `<div class="muted">No results in your corpus for this query.</div>`) + `</div>`;
      }).join("");
      body.innerHTML = `<div class="hint muted">${esc(note || "")} ${esc(grading || "")}</div>` + blocks;
      _gbUpdateCoverage();
    }
    function goldBuilderGrade(qi, aid, g) {
      const q = _gbQueries && _gbQueries[qi]; if (!q) return;
      q.relevances[aid] = g;   // grade IN PLACE (never re-render — keeps keyboard focus)
      const row = document.querySelector(`.gb-row[data-q="${qi}"][data-a="${aid}"]`);
      if (row) row.querySelectorAll("button").forEach((b) => b.classList.toggle("active", +b.dataset.g === g));
      _gbUpdateCoverage();
    }
    function goldBuilderKey(ev, qi, aid) {
      if (ev.key === "0" || ev.key === "1" || ev.key === "2") { ev.preventDefault(); goldBuilderGrade(qi, aid, +ev.key); }
    }
    function _gbUpdateCoverage() {
      const el = $("gold-builder-cov"); if (!el) return;
      let graded = 0, total = 0; const langs = {};
      (_gbQueries || []).forEach((q) => {
        const n = Object.keys(q.relevances).length; total += n;
        if (n) { graded++; langs[q.language] = (langs[q.language] || 0) + 1; }
      });
      const langStr = Object.keys(langs).length ? " · by language " + JSON.stringify(langs) : "";
      el.textContent = `Coverage: ${graded}/${(_gbQueries || []).length} queries graded · ${total} judgements${langStr}`;
    }
    async function goldBuilderSave(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const path = (($("gold-builder-path") && $("gold-builder-path").value) || "").trim();
      if (!path) { if (typeof toast === "function") toast(t("Enter a save path first."), "err"); return; }
      if (!_gbQueries || !_gbQueries.length) { if (typeof toast === "function") toast(t("Load + grade queries first."), "err"); return; }
      const queries = _gbQueries.map((q) => ({ id: q.id, query: q.query, language: q.language, axis: q.axis, relevances: q.relevances }));
      if (btn) btn.disabled = true;
      try {
        const r = await api("/api/diagnostics/gold-builder/save", { method: "POST", body: JSON.stringify({ path, queries }) });
        const c = r.coverage || {};
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
        if (typeof toast === "function") {
          toast(tf("Saved · graded queries: {queries} · judgements: {judgements}",
            { queries: c.graded_queries || 0, judgements: c.total_judgements || 0 }));
        }
        const el = $("gold-builder-cov");
        // Row 361: the line follows a language switch (ooLiveHtml). The path and the per-language counts are data,
        // each isolated in <bdi translate="no">; the counts read "fr 12, de 4", not the raw JSON shown before.
        const byLang = c.by_language || {};
        const langs = Object.keys(byLang).map((k) => `${k} ${byLang[k]}`).join(", ");
        const data = { path: String(r.saved == null ? "" : r.saved), languages: langs };
        const judgements = c.total_judgements || 0;
        if (el) ooLiveHtml(el, () => {
          return esc(String(tf("Saved to {path}. Judgements: {judgements} ({languages}). Point the IR-eval run below at this path.",
            { judgements, path: "\u0001path\u0002", languages: "\u0001languages\u0002" })))
            .replace(/\u0001(\w+)\u0002/g, (m, k) => `<bdi translate="no">${esc(data[k])}</bdi>`);
        });
      } catch (e) { if (typeof toast === "function") toast(_failMsg("Save failed: {error}", e), "err"); }
      if (btn) btn.disabled = false;
    }

    // ---- E-S2 (2026-08-01, rulings 14-16): the COMPARATIVE model bench ---- //
    // Freeze the inputs once, grade the anchors once, then measure every roster
    // model over exactly those inputs. The panel deliberately shows the REFUSALS as
    // prominently as the results: a model that is not installed, a backend that is
    // unreachable and an ungraded anchor set are all facts the reader of the numbers
    // needs, and hiding them would make a partial bench read as a complete one.
    let _mbAnchors = null, _mbPolling = false;

    async function mbBuildBatch(btn) {
      const out = $("mb-batch"); if (btn) btn.disabled = true;
      try {
        const d = await api("/api/diagnostics/model-bench/batch", { method: "POST", body: JSON.stringify({}) });
        _mbRenderBatch(d);
      } catch (e) { if (out) out.innerHTML = `<div class="note err">${esc((e && e.message) || String(e))}</div>`; }
      if (btn) btn.disabled = false;
    }

    function _mbRenderBatch(d) {
      const out = $("mb-batch"); if (!out) return;
      if (!d || d.available === false) {
        out.innerHTML = `<span class="muted">${(d && d.reason) ? ooSaidHtml(d, "reason") : esc("no frozen batch yet")}</span>`;
        return;
      }
      const strata = (d.keyword_strata || []).map((s) =>
        `${ooLangCell(s.language)} ${esc(String(s.n))} (${esc(String(s.n_head))} head · ${esc(String(s.n_tail))} tail)`).join(" · ");
      out.innerHTML = `<b>${d.n_keywords || 0}</b> keywords · <b>${d.n_sources || 0}</b> sources · `
        + `${(d.source_tag_vocabulary || []).length} tags · digest <code>${esc(d.digest || "?")}</code>`
        + `<div class="hint muted">${strata}</div>`
        + ((d.normalized_collisions || []).length
          ? `<div class="hint muted">${d.normalized_collisions.length} term group(s) differ only by case or accents — matched by exact echo only.</div>` : "");
    }

    async function mbAnchorsLoad(btn) {
      const body = $("mb-anchors-body"); if (!body) return;
      if (btn) btn.disabled = true;
      try {
        const d = await api("/api/diagnostics/model-bench/anchors?sample=50");
        _mbAnchors = (d.candidates || []).map((c) => ({ term: c.term, language: c.language, verdict: null, kind: null }));
        _mbRenderAnchors();
      } catch (e) { body.innerHTML = `<div class="note err">${esc((e && e.message) || String(e))}</div>`; }
      if (btn) btn.disabled = false;
    }

    function _mbRenderAnchors() {
      const body = $("mb-anchors-body"); if (!body) return;
      const rows = (_mbAnchors || []).map((a, i) => {
        const vb = ["junk", "content", "unsure"].map((v) =>
          `<button class="tiny${a.verdict === v ? " active" : ""}" data-v="${v}" data-on-click="mbAnchorGrade(${i},'${v}')">${v[0].toUpperCase()}</button>`).join("");
        const kb = ["person", "org", "place", "other"].map((k) =>
          `<button class="tiny${a.kind === k ? " active" : ""}" data-k="${k}" data-on-click="mbAnchorKind(${i},'${k}')">${esc(k)}</button>`).join("");
        return `<div class="mb-row" tabindex="0" data-i="${i}" data-on-keydown="mbAnchorKey(event,${i})" style="display:flex;gap:8px;align-items:center;padding:2px 0">`
          + `<span style="min-width:78px">${vb}</span>`
          + `<span style="min-width:170px" translate="no">${esc(a.term)}</span>`
          + `<span class="muted" style="font-size:11px;min-width:26px">${ooLangCell(a.language)}</span>`
          + `<span>${kb}</span></div>`;
      }).join("");
      body.innerHTML = `<div class="hint muted">J = junk · C = content · U = unsure on a focused row. A kind is optional — leaving it blank costs one kind case, an invented kind costs the measurement.</div>` + rows;
      _mbUpdateAnchorCov();
    }

    function mbAnchorGrade(i, v) {
      const a = _mbAnchors && _mbAnchors[i]; if (!a) return;
      a.verdict = v;   // in place, never a re-render — keeps keyboard focus
      const row = document.querySelector(`.mb-row[data-i="${i}"]`);
      if (row) row.querySelectorAll("button[data-v]").forEach((b) => b.classList.toggle("active", b.dataset.v === v));
      _mbUpdateAnchorCov();
    }

    function mbAnchorKind(i, k) {
      const a = _mbAnchors && _mbAnchors[i]; if (!a) return;
      a.kind = (a.kind === k) ? null : k;
      const row = document.querySelector(`.mb-row[data-i="${i}"]`);
      if (row) row.querySelectorAll("button[data-k]").forEach((b) => b.classList.toggle("active", b.dataset.k === a.kind));
      _mbUpdateAnchorCov();
    }

    function mbAnchorKey(ev, i) {
      const map = { j: "junk", c: "content", u: "unsure" };
      const v = map[(ev.key || "").toLowerCase()];
      if (v) { ev.preventDefault(); mbAnchorGrade(i, v); }
    }

    function _mbUpdateAnchorCov() {
      const el = $("mb-anchors-cov"); if (!el) return;
      const all = _mbAnchors || [];
      const graded = all.filter((a) => a.verdict).length;
      el.textContent = all.length ? `${graded}/${all.length} graded` : "";
    }

    async function mbAnchorsSave(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = (_mbAnchors || []).filter((a) => a.verdict)
        .map((a) => (a.kind ? { term: a.term, verdict: a.verdict, kind: a.kind } : { term: a.term, verdict: a.verdict }));
      if (!rows.length) { if (typeof toast === "function") toast(t("Grade at least one anchor first."), "err"); return; }
      if (btn) btn.disabled = true;
      try {
        const r = await api("/api/diagnostics/model-bench/anchors", { method: "POST", body: JSON.stringify({ anchors: rows }) });
        if (typeof toast === "function") toast(`Saved ${r.n} anchors.`);
      } catch (e) { if (typeof toast === "function") toast(_failMsg("Save failed: {error}", e), "err"); }
      if (btn) btn.disabled = false;
    }

    function _mbPaint(st) {
      // ONE button since the one-model ruling, so the painter targets it directly.
      // It used to paint a second, comparative control; leaving that id here would
      // have made the surviving button silently unpaintable — running for tens of
      // minutes with nothing on screen saying so.
      const btn = $("mb-default-btn"), el = $("mb-default-status");
      const running = st && st.state === "running";
      if (btn) {
        btn.dataset.running = running ? "1" : "0";
        btn.textContent = running ? "Stop the bench" : "Bench the model (this backend)";
      }
      const p = (st && st.progress) || {};
      if (el) {
        el.textContent = running
          ? `${p.done || 0}/${p.total || "?"} · ${p.detail || ""}`
          : (st && st.state === "error" ? `failed: ${st.error || ""}` : "");
      }
      if (!running && st && st.result) _mbRenderResult(st.result);
    }

    function _mbRenderResult(res) {
      const out = $("mb-result"); if (!out || !res) return;
      if (res.status === "refused") {
        out.innerHTML = `<div class="note err">${esc(res.detail || res.reason || "refused")}</div>`;
        return;
      }
      const rows = Object.keys(res.results || {}).map((key) => {
        const r = res.results[key], tk = r.tasks || {};
        const bits = [];
        const tri = tk.triage || {};
        if (tri.format_validity != null) bits.push(`triage validity ${tri.format_validity}`);
        if (tri.valid_verdicts_per_s != null) bits.push(`${tri.valid_verdicts_per_s}/s`);
        // WITH ITS DENOMINATOR. Bare "canary FAILED" read identically for a model
        // that failed 2 of 36 canary slots and three that failed 36 of 36 — the one
        // distinction a comparative bench exists to make.
        if (tri.canary && tri.canary.ok === false) {
          bits.push(tri.canary.checked
            ? `canary ${tri.canary.failed_n || 0}/${tri.canary.checked} FAILED`
            : "canary FAILED");
        }
        const stg = tk.source_tags || {};
        if (stg.format_validity != null) bits.push(`tags validity ${stg.format_validity}`);
        const ld = tk.langdetect || {};
        if (ld.accuracy_over_all != null) bits.push(`langdetect ${ld.accuracy_over_all} (n=${ld.n})`);
        const xl = tk.translation || {};
        if (xl.in_target_rate != null) {
          // The RATE with what it was taken over, and the unmeasurable count beside
          // it: an answer the referee refused to read is a gap in the check, not a
          // failed translation, and the two must not be read as one number.
          const judged = (xl.asked || 0) - (xl.unmeasurable || 0);
          bits.push(`translation in-target ${xl.in_target_rate} (${xl.in_target}/${judged})`);
          if (xl.unmeasurable) bits.push(`${xl.unmeasurable} unmeasurable`);
          if (xl.echoed) bits.push(`${xl.echoed} echoed the source`);
        }
        if (r.tasks_not_asked) bits.push(`not asked: ${r.tasks_not_asked.tasks.join(", ")}`);
        // THE DEVICE, on the row. Ollama falling back to the CPU makes every timing
        // beside it a measurement of a different machine, and the reader has to see
        // that where they read the numbers — not only in the JSON.
        const dev = (r.device || {}).device;
        if (dev && dev !== "gpu") bits.push(dev === "cpu" ? "ran on CPU" : `device: ${dev}`);
        const errs = Object.keys(tk).filter((k) => tk[k] && tk[k].status === "error");
        if (errs.length) bits.push(`errors: ${errs.join(", ")}`);
        return `<div><b>${esc(key)}</b>${r.quantization ? ` <span class="muted">${esc(r.quantization)}</span>` : ""} — ${esc(bits.join(" · ") || "no metrics")}</div>`;
      }).join("");
      // A skip names the model where there IS one. A roster model with no build for
      // this backend has no identifier to print — nothing to install, so nothing to
      // name — and its roster key is the only thing that says WHICH model is absent.
      const skipped = (res.skipped || []).map((s) => {
        const who = s.model || s.roster_key || "";
        return `${esc(s.backend)}${who ? " · " + esc(who) : ""} — ${ooSaidHtml(s, "reason")}`;
      }).join("<br>");
      out.innerHTML = rows
        + (res.pairs_pending && res.pairs_pending.length
          ? `<div class="hint muted" style="margin-top:4px">Not yet measured: ${esc(res.pairs_pending.join(", "))}</div>` : "")
        + (skipped ? `<div class="hint muted" style="margin-top:4px">${skipped}</div>` : "")
        + (res.anchors && res.anchors.available === false
          ? `<div class="card-caveat" style="margin-top:4px">No graded anchors: accuracy against a human grade is UNMEASURED. Models agreeing is not either being right.</div>` : "")
        + `<div class="hint muted" style="margin-top:4px">${ooSaidHtml(res, "caveat")}</div>`;
      mbShowGates();
    }

    // E-S3: what the bench's per-language verdicts actually gate. Shown BESIDE the
    // results, because a measurement nobody can act on is a dead end — and because
    // the two gate shapes behave oppositely on unmeasured input, which the reader
    // has to be told rather than left to infer.
    async function mbShowGates() {
      const out = $("mb-gates"); if (!out) return;
      try {
        const d = await api("/api/diagnostics/model-bench/gates");
        const rows = Object.keys(d.gates || {}).map((task) => {
          const g = d.gates[task] || {};
          const keys = Object.keys(g);
          if (!keys.length) return `<div><b>${esc(task)}</b> — no bench evidence</div>`;
          const on = keys.filter((k) => g[k].active === true).sort();
          const off = keys.filter((k) => g[k].active === false).sort();
          const un = keys.filter((k) => g[k].active == null).sort();
          const wired = (d.wired || []).includes(task) ? "" : " (computed, not yet applied)";
          return `<div><b>${esc(task)}</b>${esc(wired)} — `
            + `cleared: ${esc(on.join(", ") || "none")}`
            + (off.length ? ` · refused: ${esc(off.join(", "))}` : "")
            + (un.length ? ` · unmeasured: ${esc(un.join(", "))}` : "") + `</div>`;
        }).join("");
        out.innerHTML = rows + `<div class="hint muted" style="margin-top:4px">${ooSaidHtml(d, "caveat")}</div>`;
      } catch (e) { out.textContent = ""; }
    }

    async function _mbPoll() {
      if (_mbPolling) return;
      _mbPolling = true;
      try {
        for (;;) {
          const st = await api("/api/diagnostics/model-bench/status");
          _mbPaint(st);
          if (st.state !== "running") break;
          await new Promise((r) => setTimeout(r, 4000));
        }
      } catch (e) { /* a poll failure must never wedge the button */ }
      finally { _mbPolling = false; }
    }

    // Measure THE model on whichever backend the operator has running.
    //
    // RULED 2026-08-12: the operator manages the backends, so this sends nothing that
    // could start, stop or switch one. There is no mode flag any more -- with one model
    // the bench has one mode, and a flag whose only legal value is true is a flag that
    // will eventually be passed wrongly. Two runs, one per backend, compared afterwards;
    // each report says which backend and which device it measured, which is what makes
    // the pair comparable at all.
    async function mbRun(btn) {
      const on = btn && btn.dataset.running === "1";
      try {
        if (on) await api("/api/diagnostics/model-bench/cancel", { method: "POST" });
        else await api("/api/diagnostics/model-bench/run", { method: "POST", body: "{}" });
      } catch (e) {
        if (typeof toast === "function") toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err");
      }
      _mbPoll();
    }

    // ---- ONE BUTTON: every AI check, one report ---------------------------- //
    // Maintainer 2026-08-09: "Can you simplify all AI related diagnostics into one
    // single button to test everything at once?" A background job, because the
    // throughput sweep and the live eval take minutes; the button toggles run/stop
    // rather than disabling, so a multi-minute run never leaves a dead control.
    let _aiCheckPolling = false;

    // A number-and-unit inside a line, isolated so an RTL page keeps "1.2 s" in its
    // own order (R14) -- and its space made unbreakable, so the unit never wraps away.
    function _diagIso(txt) { return "\u2068" + String(txt).replace(/ /g, "\u00a0") + "\u2069"; }
    function _aiCheckLine(label, body) {
      return `<div><b>${esc(label)}</b> — ${body}</div>`;
    }

    function _renderAiCheck(res) {
      // Row 361: drawn through ooLiveHtml, so a language switch redraws the reading it was given.
      ooLiveHtml($("aicheck-result"), () => (res ? _aiCheckHtml(res) : ""));
    }
    function _aiCheckHtml(res) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const r = res.reading || {};
      const rows = [];
      const b = r.backend || {};
      rows.push(_aiCheckLine(
        t("Backend"),
        b.available
          ? `${esc(b.serves_with || b.backend || "?")} · ${esc(b.model || "?")}`
          : `<span class="warn">${esc(b.reason || t("no backend is reachable"))}</span>`,
      ));
      const th = r.throughput;
      if (th) {
        rows.push(_aiCheckLine(
          t("Throughput"),
          // ONE keyed frame with grouped numbers (R14), not four welded fragments.
          esc(tf("{n} per hour at concurrency {c} (configured {k})", {
            n: fmtNum(th.best_calls_per_hour, 0), c: fmtNum(th.best_measured_concurrency, 0),
            k: fmtNum(th.configured_concurrency, 0) }))
          + `<div class="hint">${esc(th.action || "")}</div>`,
        ));
      }
      // The gate is reported at TWO levels, because one of them is not enough. The
      // language line answers "is this language worth a call"; the field line answers
      // "what may the model actually store", and only the second can show a field
      // refused for inventing people inside a language that otherwise cleared. Shipping
      // the payload's per-field verdicts without rendering them would have left the
      // distinction dying at this boundary instead of the one above it.
      const g = r.extraction_gate;
      if (g && !g.error) {
        // label: value through the shared frame (R2), and the per-field counts in the
        // same form (R14) -- "3 cleared" asked a count to agree with an English participle.
        let body = ooLabelHtml(esc(t("cleared")), esc((g.cleared || []).join(", ") || t("none")))
          + ((g.refused || []).length ? ` · ${ooLabelHtml(esc(t("refused")), esc(g.refused.join(", ")))}` : "")
          + ((g.unmeasured || []).length ? ` · ${ooLabelHtml(esc(t("unmeasured")), esc(g.unmeasured.join(", ")))}` : "");
        const byField = g.by_field || {};
        const fieldNames = Object.keys(byField);
        if (fieldNames.length) {
          const parts = fieldNames.map((f) => {
            const v = byField[f] || {};
            const bits = [ooLabelText(t("cleared"), fmtNum((v.cleared || []).length, 0))];
            if ((v.refused || []).length) bits.push(ooLabelText(t("refused"), fmtNum(v.refused.length, 0)));
            if ((v.unmeasured || []).length) bits.push(ooLabelText(t("unmeasured"), fmtNum(v.unmeasured.length, 0)));
            return `${esc(f)} ${esc(bits.join(" · "))}`;
          });
          body += `<div class="hint">${ooLabelHtml(esc(t("By field")), parts.join(" — "))}</div>`;
        }
        // Named, not counted: the reason says WHICH floor it hit, and that is the
        // difference between a model that invents and one that stays silent.
        //
        // D5 (ruled 2026-09-07): the list is UNCAPPED, and the 08-12 report shape puts
        // THIRTY of these lines on screen, which buries the rest of the check. Collapsed
        // behind a count — but NOT behind a calm-UI toggle, which the informed-consent
        // non-negotiable forbids outright. The <summary> IS the caveat: rendered by
        // default, in .card-caveat, stating how many refusals there are AND which fields
        // they fall on, so the actionable fact ("who is refused, thirteen times") is on
        // screen without expanding. The per-refusal reasons are one click away — the
        // flip-card layering (an equal side revealed by one click), never a hidden block.
        //
        // NOT CAPPED, deliberately: the count is exact and every refusal is listed
        // inside. A cap may bound which examples are shown; it may never bound a
        // reported number, and here it bounds neither.
        //
        // Nothing renders when there is nothing refused. A refusal banner drawn
        // unconditionally would invent a failure on a clean machine — the fabricated
        // red that is exactly as dishonest as the fabricated all-clear.
        const refusals = g.refused_fields || [];
        if (refusals.length) {
          const perField = {};
          refusals.forEach((rf) => { perField[rf.field] = (perField[rf.field] || 0) + 1; });
          const shape = Object.keys(perField)
            .map((f) => `${esc(f)} ×${perField[f]}`).join(" · ");
          body += `<details class="gate-refused"><summary class="card-caveat">`
            + `${ooLabelHtml(esc(t("Refused fields")), `${esc(fmtNum(refusals.length, 0))} — ${shape}`)}</summary>`
            + refusals.map((rf) =>
              `<div class="card-caveat">${ooLangCell(rf.language)} · ${esc(rf.field)} — `
              + `${ooSaidHtml(rf, "reason")}</div>`).join("")
            + `</details>`;
        }
        // "cleared" over-reads without this: a language here cleared at least one field.
        const partly = (g.partly_cleared || [])
          .map((p) => `${ooLangCell(p.language)} (${esc((p.not_cleared || []).join(", "))})`);
        if (partly.length) {
          body += `<div class="hint">${ooLabelHtml(esc(t("Cleared for some fields only")), partly.join(", "))}</div>`;
        }
        if (g.no_field_verdicts) {
          body += `<div class="hint">${ooSaidHtml(g.no_field_verdicts, "reason")}</div>`;
        }
        rows.push(_aiCheckLine(t("Extraction gate"), body));
      }
      // WHAT THE BENCH COVERED, never a headline number for it: the numbers are per
      // model, per task, per language, and a single figure over those is the composite
      // the whole bench exists to refuse. This says what is IN the table.
      const m = r.models;
      if (m && !m.refused) {
        const ran = (m.pairs_measured || []).length;
        const both = m.same_model_on_both_backends || [];
        const skipped = Object.entries(m.skipped_by_reason || {})
          .map(([why, who]) => `${esc(why)} (${who.length})`).join(" · ");
        rows.push(_aiCheckLine(
          t("Models measured"),
          esc(ran === 1 ? tf("{n} model/backend pair", { n: fmtNum(1, 0) })
            : tf("{n} model/backend pairs", { n: fmtNum(ran, 0) }))
          + (both.length ? ` · ${esc(tf("{n} on both backends", { n: fmtNum(both.length, 0) }))}` : "")
          + (skipped ? `<div class="hint">${ooLabelHtml(esc(t("skipped")), skipped)}</div>` : "")
          + `<div class="hint">${ooLabelHtml(esc(t("Anchor accuracy")), esc(m.anchor_accuracy || ""))}</div>`,
        ));
      } else if (m && m.refused) {
        rows.push(_aiCheckLine(t("Models measured"), `<span class="warn">${esc(m.refused)}</span>`));
      }
      // Every step, with its own time — including the ones that failed, because a
      // report from a half-broken machine is most useful when it says which half.
      const steps = (res.steps || []).map((s) =>
        `${esc(s.step)} ${s.ok ? "✓" : "✗"} ${esc(_diagIso(tf("{n} s", { n: fmtNum(Number(s.seconds) || 0, 2) })))}`
        + (s.ok ? "" : ` <span class="warn">${esc((s.error || "").slice(0, 120))}</span>`),
      ).join(" · ");
      rows.push(`<div class="hint" style="margin-top:4px">${steps}</div>`);
      const sep = (res.not_run_here || []).map((n) => _aiNotRunHereLine(n, t)).join("<br>");
      if (sep) rows.push(`<div class="hint muted" style="margin-top:4px">${ooLabelHtml(esc(t("Not part of this check")), sep)}</div>`);
      if (res.caveat) rows.push(`<div class="card-caveat" style="margin-top:4px">${ooSaidHtml(res, "caveat")}</div>`);
      return rows.join("");
    }

    function _paintAiCheck(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const btn = $("aicheck-btn"), el = $("aicheck-status");
      const running = st && st.state === "running";
      if (btn) {
        btn.dataset.running = running ? "1" : "0";
        // The ENGLISH label, for the walker to translate and to translate again on a switch (row 361): the button
        // carries a translated title, which ooLive's marker would freeze.
        btn.textContent = running ? "Stop the AI checks" : "Run all AI checks";
      }
      const p = (st && st.progress) || {};
      ooLive(el, () => running
        ? `${p.done || 0}/${p.total || "?"} · ${p.detail || ""}`
        : (st && st.state === "error" ? `${t("failed:")} ${st.error || ""}` : ""));
      if (!running && st && st.result) _renderAiCheck(st.result);
    }

    async function _aiCheckPoll() {
      if (_aiCheckPolling) return;
      _aiCheckPolling = true;
      try {
        for (;;) {
          const st = await api("/api/diagnostics/ai-check/status");
          _paintAiCheck(st);
          if (st.state !== "running") break;
          await new Promise((r) => setTimeout(r, 2000));
        }
      } catch (e) { /* a poll failure must never wedge the button */ }
      finally { _aiCheckPolling = false; }
    }

    async function runAiCheck(btn) {
      const on = btn && btn.dataset.running === "1";
      // The deep run adds the model bench: tens of minutes rather than minutes, running
      // the frozen batch through the model task by task. That is worth one confirm — it
      // is resumable, so the honest promise is "cancelling keeps what it measured", not
      // "you can undo this". It no longer restarts anything: since the one-model ruling
      // the bench measures whatever backend is already serving and manages nothing, so
      // there is also no download to survey and consent to first.
      const deep = !on && !!($("aicheck-deep") || {}).checked;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (deep && !confirm(t("Benching the model takes tens of minutes. It measures whichever backend is already running and starts, stops and switches nothing. It is resumable: cancelling keeps what it measured. Start it?"))) return;
      try {
        if (on) await api("/api/diagnostics/ai-check/cancel", { method: "POST" });
        else await api("/api/diagnostics/ai-check/run", { method: "POST", body: JSON.stringify({ deep }) });
      } catch (e) {
        if (typeof toast === "function") toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err");
      }
      _aiCheckPoll();
    }

    // ---- T10 slice 1: the corpora window (keyword-click entry) ---- //

    // ---- FIELD DATA (maintainer 2026-11-09) ---- //
    // ONE button (#field-data-btn): «one or several files are downloaded and I take care of sending
    // them back to you». It replaced the Field checks panel (R603) and the two TEMP source/article
    // exports. FIELD_DATA_EXPORTS is what it saves, in order; add an entry when new work needs data
    // only the operator's machine holds, and drop one once it has answered. Every entry is a
    // loopback read-only export whose own route already scrubs what it writes: nothing goes online.
    const FIELD_DATA_EXPORTS = [
      // Sources and articles: the per-source quality bundle (counts, keyword fingerprints, a bounded
      // text sample; private newsletter bodies stay gated), then one stored article per source as
      // zips of at most 200 KB, walked by the server's cursor header.
      // zipEnd (row 786): this zip is streamed as it is made, so its END is read before it is saved (_fieldZipEnd).
      {kind: "file", url: "/api/diagnostics/source-quality?download=1", name: "oo-field-{press}-source-quality.zip", zipEnd: true},
      {kind: "cursor", url: "/api/diagnostics/source-samples?after=", next: "X-Source-Samples-Next", name: "oo-field-{press}-source-samples-{n}.zip"},
      // Cards (Lane X, 2026-11-14): every Home card as served, its evidence and the card quality checks, one zip.
      // POST (R694): it reads article text. scripts/card_quality_report.py reads it back.
      {kind: "file", method: "POST", url: "/api/diagnostics/field-cards", name: "oo-field-{press}-cards.zip"},
      // Sources (2026-11-14): this instance's verdicts on the shipped sources (scripts/merge_source_qualification.py folds
      // them into configs/source_qualification.yml), and the sources it qualified that no shipped catalogue has, PROPOSED
      // for review (scripts/propose_source_additions.py). Nothing is added to a catalogue without a reviewed pull request.
      {kind: "file", url: "/api/diagnostics/source-qualification-export?download=1", name: "oo-field-{press}-source-qualification.json"},
      {kind: "file", method: "POST", url: "/api/diagnostics/field-candidate-sources", name: "oo-field-{press}-candidate-sources.zip"},
      // OSM daily change files (row 117, 0.6 gate row B): what each applied file cost (bytes, fetch and apply seconds), the
      // Diagnostics zip's own osm-change-files.json member (about 20 KB), so the measured daily diff cost can be sent back.
      {kind: "file", url: "/api/osm/change-files", name: "oo-field-{press}-osm-change-files.json"},
      // Wikipedia coverage per edition (row 260, 0.6 gate row D): the lane's counters as Living sources and the Diagnostics zip's
      // soak-window.json read them -- counts, dates, edition codes and reason tokens, no title, text or address -- so the report for
      // the twelve editions can be read back from a real run (scripts/wiki_coverage_readback.py).
      {kind: "file", url: "/api/wiki/lane/counters", name: "oo-field-{press}-wiki-coverage.json"},
      // Law coverage (row 267, 0.6 gate row C): the floor countries by state, the twelve-language tally and zh on its own line,
      // the Diagnostics zip's own law-coverage.json and the report Living sources draws (about 37 KB on the 140-country floor),
      // read back by scripts/law_coverage_readback.py, which prints codes, states, counts and dates only.
      {kind: "file", url: "/api/diagnostics/law-coverage?download=1", name: "oo-field-{press}-law-coverage.json"},
      // Elections (row 266, 0.6 gate row A): the elections floor with the Wikidata snapshot run layered in -- the snapshot's
      // state, date, age and counts, the floor's four states -- country codes, counts, dates, entry titles and the reasons a
      // date is absent; no path or address (scripts/elections_readback.py).
      {kind: "file", url: "/api/diagnostics/elections-floor", name: "oo-field-{press}-elections-floor.json"},
      // Climate fetches per dataset (row 265, 0.6 gate row A): read from each unit's own fetch record, the publisher's host, counts,
      // dates and fixed reason tokens (kill_switch, robots, http_403, ...); no unit, address or station is named, so the operator's
      // real-host run can be read back dataset by dataset (scripts/climate_readback.py). A few kilobytes.
      {kind: "file", url: "/api/climate/fetch-record", name: "oo-field-{press}-climate-fetches.json"},
      // The import's own record (row 414, 2026-11-24): where a long import's time went. Run journals, import reports and the
      // re-index drain's metrics (its rate against the store's size included), numbers and the app's own tokens only, each file
      // at most 200 KB by the server's own cut, oldest dropped first. None of the three reads the corpus.
      {kind: "file", url: "/api/diagnostics/field-run-journal", name: "oo-field-{press}-run-journal.json"},
      {kind: "file", url: "/api/diagnostics/field-import-reports", name: "oo-field-{press}-import-reports.json"},
      {kind: "file", url: "/api/diagnostics/field-drain-status", name: "oo-field-{press}-drain-status.json"},
      // Keyword rows per normalized term (row 531, R870): how many rows one term owns, as percentiles, plain and weighted by
      // mentions, with the counts of terms and rows. Counts only, never a term, id, language or source; not read during an import.
      {kind: "file", url: "/api/diagnostics/field-keyword-fanout", name: "oo-field-{press}-keyword-fanout.json"},
    ];
    // Every file the button saves is at most this size (maintainer 2026-11-14: «create smaller files», about half
    // the parts would not upload; every part that did was under 175 KB; 200 KB since 2026-11-15, «the loop has to limit itself to 200kb files»). A larger file is cut into numbered byte
    // pieces, name-part-001-of-003.zip and so on, which join back by plain concatenation in that order.
    const FIELD_PART_BYTES = 200 * 1000;
    // Pieces are saved one at a time with a pause between them: a browser drops or prompts on downloads started in a
    // tight loop, and a lost piece cannot be joined. The number is padded to the width of the count, so a glob sorts them.
    // Row 786. How a streamed zip ENDS, from its last bytes (the end record is the last thing a zip writer writes,
    // 22 bytes and then the archive comment, neither compressed): "broken" when there is no end record there (the
    // stream was cut, or the server failed after it had begun: the answer is still a 200), "stopped" when the server
    // marked the archive as ended early (the comment "oo-stopped": memory was short, or an error; the manifest inside
    // says which and what is missing), else "whole". The token is src/analytics/source_quality.py's ZIP_STOPPED_COMMENT.
    function _fieldZipEnd(tail) {
      const sig = (at) => at >= 0 && tail[at] === 0x50 && tail[at + 1] === 0x4b && tail[at + 2] === 0x05 && tail[at + 3] === 0x06;
      const mark = "oo-stopped", n = tail.length;
      const at = n - 22 - mark.length;
      if (sig(at) && tail[n - mark.length - 2] === mark.length && tail[n - mark.length - 1] === 0
          && Array.from(tail.slice(n - mark.length), (c) => String.fromCharCode(c)).join("") === mark) return "stopped";
      if (sig(n - 22) && tail[n - 2] === 0 && tail[n - 1] === 0) return "whole";
      return "broken";
    }
    async function _fieldSaveParts(blob, name, pause, check) {
      if (check) await check(blob);   // throws: nothing of a file that does not end as it should is saved
      if (blob.size <= FIELD_PART_BYTES) { _fieldSave(blob, name); return 1; }
      const n = Math.ceil(blob.size / FIELD_PART_BYTES);
      const width = Math.max(3, String(n).length);
      const pad = (k) => String(k).padStart(width, "0");
      const dot = name.lastIndexOf(".");
      const stem = dot > 0 ? name.slice(0, dot) : name, ext = dot > 0 ? name.slice(dot) : "";
      for (let k = 0; k < n; k++) {
        _fieldSave(blob.slice(k * FIELD_PART_BYTES, (k + 1) * FIELD_PART_BYTES), `${stem}-part-${pad(k + 1)}-of-${pad(n)}${ext}`);
        if (k + 1 < n) await pause();
      }
      return n;
    }
    function _fieldSave(blob, name) {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 60000);
    }
    // Row 839. An export refused as busy (429) is asked again before it is skipped, only as the server's own Retry-After
    // says (no header, or one that is not a number: no figure, so no retry, never a guessed wait). Bounded: at most
    // FIELD_BUSY_TRIES retries per export and FIELD_BUSY_WAIT_MS of waiting per press, measured on the clock; a stated wait that would pass
    // that total is not started (waiting less than the server said answers nothing). A wait is at least 1 s.
    const FIELD_BUSY_TRIES = 3;
    const FIELD_BUSY_WAIT_MS = 60 * 1000;
    async function downloadFieldData(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? v[k] : m)));
      const out = $("field-data-status");
      const say = (render) => ooLive(out, render);   // row 361/365: the line follows a language switch
      if (btn) btn.disabled = true;
      let files = 0, partial = false;
      // Row 798: one export of each kind runs at a time (another tab, or a press still running). The refused one is
      // skipped (row 839: once asking again as the server said has not helped) and the others are still saved. Row 839:
      // the line then names what was not saved, by the end of the file name it would have had (the part after the press
      // stamp, which every file of a press shares; a refused 429 carries no instance tag to build the whole name from).
      // Row 855: a refused page of a paged export ends its walk, so the pieces after it are not saved either, and how
      // many there are is the server's to know: its name then reads "{name} and the ones after it" (after = true).
      const skipped = [];
      // R1046 (row 1090): an export the server refuses while the library is stored in several parts is skipped, the others
      // are still saved, and the line names it with the server's reason (in the reader's language).
      const splitSkipped = [];
      let splitWhy = null;   // the refusal body: translated at each paint, so a language switch repaints it too
      const splitRefusal = async (r, name) => {
        if (r.status !== 409) return false;
        const data = await r.json().catch(() => null);
        const d = data && data.detail;
        if (!d || typeof d !== "object" || d.reason !== "library_split") return false;
        splitWhy = data;
        const tail = name.replace("oo-field-{press}-", "");
        if (!splitSkipped.includes(tail)) splitSkipped.push(tail);
        return true;
      };
      const notSplit = () => splitSkipped.length
        ? tf("Not saved: {names}.", {names: ooListJoin(splitSkipped.map((m) => _ltrIsolate(m)))}) + " " + _apiErrorMessage(splitWhy) : "";
      const refused = (name, after) => {
        const tail = name.replace("oo-field-{press}-", "");
        if (!skipped.some((m) => m.name === tail)) skipped.push({name: tail, after: !!after});
      };
      // The "Not saved" sentence for the names collected so far ("" when there is none), for the Done line and, since
      // row 860, the Stopped line. Each name is its own left-to-right run: in a right-to-left line two names beside each
      // other would join into one run and the words about the later pieces would show beside the wrong file.
      const notSaved = (gone) => {
        const miss = gone.map((m) => { const nm = _ltrIsolate(m.name); return m.after ? tf("{name} and the ones after it", {name: nm}) : nm; });
        return miss.length ? tf("Not saved, the app was busy: {names}.", {names: ooListJoin(miss)}) : "";
      };
      const zipEnd = async (blob) => {
        const end = _fieldZipEnd(new Uint8Array(await blob.slice(Math.max(0, blob.size - 64)).arrayBuffer()));
        if (end === "broken") throw new Error(t("Incomplete"));
        if (end === "stopped") partial = true;
      };
      const pause = () => new Promise((res) => setTimeout(res, 400));   // let the browser take each download
      // Row 839: the fetch of one export, asked again after a 429 as described above. The wait runs in timer slices of at
      // most 1 s and is given up (the export is then skipped as before) once the status line has left the page.
      let waited = 0;
      const ask = async (url, init) => {
        for (let tries = 0; ; tries++) {
          const r = await fetch(url, init);
          if (r.status !== 429 || tries >= FIELD_BUSY_TRIES) return r;
          const raw = r.headers.get("Retry-After");
          const s = /^\s*\d+(\.\d+)?\s*$/.test(raw || "") ? Number(raw) : NaN;
          if (!isFinite(s)) return r;
          const ms = Math.max(1000, Math.ceil(s * 1000));
          if (waited + ms > FIELD_BUSY_WAIT_MS) return r;
          // The clock, not the count of slices: a throttled background tab stretches a 1 s timer, and the time it really
          // took is what is charged to the wait and to the press total (it can pass the total by one such slice at most).
          for (let left = ms; left > 0;) {
            if (out && out.isConnected === false) return r;
            const slice = Math.min(1000, left), t0 = Date.now();
            await new Promise((res) => setTimeout(res, slice));
            const took = Math.max(slice, Date.now() - t0);
            waited += took;
            left -= took;
          }
        }
      };
      // Every file of one press carries the press time and the instance (several instances, each with its own data folder,
      // send their files back together): {press} = YYYYMMDD-HHMM-<the server's X-OO-Instance: a random tag kept in its data folder, nothing about its path>.
      const d = new Date();
      const p2 = (x) => String(x).padStart(2, "0");
      const stamp = `${d.getFullYear()}${p2(d.getMonth() + 1)}${p2(d.getDate())}-${p2(d.getHours())}${p2(d.getMinutes())}`;
      const named = (tpl, r) => tpl.replace("{press}", () => `${stamp}-${r.headers.get("X-OO-Instance") || "p" + (location.port || "80")}`);
      try {
        for (const ex of FIELD_DATA_EXPORTS) {
          if (ex.kind === "file") {
            { const n = files; say(() => tf("Saving… {files} files so far.", {files: n})); }
            const r = await ask(ex.url, ex.method ? {method: ex.method} : undefined);
            if (r.status === 429) { refused(ex.name); continue; }
            if (await splitRefusal(r, ex.name)) continue;
            if (!r.ok) throw new Error("HTTP " + r.status);
            files += await _fieldSaveParts(await r.blob(), named(ex.name, r), pause, ex.zipEnd ? zipEnd : null);
            await pause();
            continue;
          }
          let after = 0, part = 0;
          for (;;) {
            { const n = files; say(() => tf("Saving… {files} files so far.", {files: n})); }
            const r = await ask(ex.url + after);
            if (r.status === 429) { refused(ex.name.replace("{n}", () => String(part + 1).padStart(3, "0")), true); break; }
            if (await splitRefusal(r, ex.name.replace("{n}", () => String(part + 1).padStart(3, "0")))) break;
            if (!r.ok) throw new Error("HTTP " + r.status);
            part += 1;
            files += await _fieldSaveParts(await r.blob(), named(ex.name, r).replace("{n}", () => String(part).padStart(3, "0")), pause);
            const nxt = r.headers.get(ex.next);
            if (!nxt || !(Number(nxt) > after)) break;   // a cursor that does not advance can never loop
            after = Number(nxt);
            await pause();
          }
        }
        // A zip the server ended early was saved (it opens, and its manifest says what is missing): the line says so.
        // Row 839: the exports still refused as busy after the retries are named (this sentence is about those only).
        { const n = files, cut = partial, gone = skipped.slice(); say(() => {
          const miss = notSaved(gone), split = notSplit();
          return tf("Done: {files} files.", {files: n}) + (cut ? " " + t("(stopped early — partial)") : "") + (miss ? " " + miss : "")
            + (split ? " " + split : ""); }); }
      } catch (e) {
        // Row 860: a press that stops (a network error, an HTTP 500) still names what was refused as busy before the
        // stop. That sentence comes first: it ends with its own full stop, and the reason, which is data, stays last.
        const n = files, msg = e && e.message, gone = skipped.slice();   // the server's words are data
        say(() => {
          const miss = notSaved(gone), split = notSplit();   // R1046: the parts skipped as split are named here too
          return (miss ? miss + " " : "") + (split ? split + " " : "")
            + tf("Stopped after {files} files: {why}", {files: n, why: msg || t("unknown error")}); });
      } finally {
        if (btn) btn.disabled = false;
      }
    }
