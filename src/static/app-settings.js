/* app-settings.js — Settings, help, AI models

   The docs/help viewer and the health pill, Ollama install and the model catalog,
   LLM prompts, language detection, custom extractors, the Settings load/save cycle,
   the keyword filter, the card catalog, and newsletter / PDF import.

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
    let _docList = null, _docSlug = null, _docRaw = "", _docBanner = "", _docGen = 0;
    async function ensureDocList() {   // fetch the list once (also feeds the palette)
      if (_docList === null) {
        try { _docList = (await api("/api/docs")).docs || []; } catch (e) { _docList = []; }
      }
      return _docList;
    }
    async function loadDocs() {
      await ensureDocList();
      if (!_docList.length) { $("doc-nav").innerHTML = '<div class="muted">Docs unavailable.</div>'; return; }
      $("doc-nav").innerHTML = _docList.map(d =>
        `<button class="doc-link ${d.slug === _docSlug ? "active" : ""}" ${d.available ? "" : "disabled"}
           data-on-click="openDoc(${esc(JSON.stringify(d.slug))})">${esc(d.title)}<small>${esc(d.blurb)}</small></button>`).join("");
      if (!_docSlug) openDoc((_docList.find(d => d.slug === "user-manual") || _docList[0] || {}).slug);
    }
    // THE COVERAGE FIGURE'S UNIT IS A SECTION: the ATX headings of a document, fenced code ignored (a `#` line in a code block is
    // not a heading). Headings are what the omnibar's Help-content group lands on and what tests/test_help_docs_translated.py
    // compares, so one unit serves the reader and the guard. It counts HEADINGS present, not translated words: the banner says so.
    function docSections(md) {
      let n = 0, fenced = false;
      for (const line of String(md == null ? "" : md).split("\n")) {
        if (/^\s{0,3}(```|~~~)/.test(line)) { fenced = !fenced; continue; }
        if (!fenced && /^#{1,6} +\S/.test(line)) n++;
      }
      return n;
    }
    // The reader's honest statement of what it was given (informed consent, x12 through OOI18N.tf; the frame translates, the
    // numbers and the language's own name do not). `wanted` is the UI language, `served` what X-OO-Doc-Lang says came back.
    // R721 (2026-11-14): native review of Help is dropped, and EVERY reader, English included, is told the text was written by
    // AI. That sentence opens every banner; it replaced the old "machine-drafted ... improve it" wording, never sits beside it.
    //  - served = an own-language draft: the AI sentence, its language, "English is authoritative" and the translated-of-total
    //    figure in headings. The figure is computed from the two documents AFTER they are loaded; with no English text to count
    //    against (`total` null) the figure is ABSENT with that reason, never a guessed number.
    //  - served = English for a non-English reader: the AI sentence, then why the page is not in their language.
    //  - English reader, English document: the AI sentence alone.
    //  - R751(b): a document kept in English only (CHANGES, SECURITY, ROADMAP; the server's X-OO-Doc-English-Only) says so to EVERY
    //    reader, English included, after the AI sentence: it changes almost daily, so no translation is offered.
    function docBannerHtml(wanted, served, done, total, language, englishOnly) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const ai = tf("This help text was written by AI and may contain mistakes.", {});
      const box = (kind, text) => `<div class="hint doc-banner" data-doc-banner="${kind}" role="note" style="border:1px solid var(--border);border-radius:8px;padding:6px 10px;margin-bottom:10px"><span>${esc(text ? ai + " " + text : ai)}</span></div>`;
      if (englishOnly) return box("english-only", tf("This document is kept in English only: it changes almost daily, so a translation would be out of date on arrival.", {}));
      if (!wanted || wanted === "en") return box("ai", "");
      if (served === "en") return box("fallback", tf("This document has no draft in this language yet ({language}), so the English original is shown.", { language }));
      if (total == null || done == null) {
        return box("draft", tf("Translation ({language}): how much of this document is translated could not be measured here. The English original is authoritative.", { language }));
      }
      return box("draft", tf("Translation ({language}): {done} of the {total} headings of the English original; that counts headings, not translated words. The English original is authoritative.", { language, done: Math.min(done, total), total }));
    }
    // `anchor` (2026-09-09) is optional and additive: the omnibar's Help-content group
    // knows which HEADING a hit sits under, and landing at the top of a 3,000-line manual
    // wastes the one thing the search just worked out. mdToHtml emits heading ids (the
    // doc-heading-anchors fix), so the id resolves; a stale or unknown anchor simply does
    // not scroll -- it must never swallow the document itself.
    async function openDoc(slug, anchor) {
      if (!slug) return;
      _docSlug = slug;
      const gen = ++_docGen;   // a load owns the pane only while it is the latest: the same document re-opened in another language must win too
      document.querySelectorAll(".doc-link").forEach(b =>
        b.classList.toggle("active", b.getAttribute("data-on-click").includes("'" + slug + "'")));
      const prose = $("doc-prose"); prose.innerHTML = '<div class="muted">Loading…</div>';
      try {
        // Serve the reader's UI language when a translated draft exists; the
        // X-OO-Doc-Lang header says what was ACTUALLY served (honest banner).
        const lang = (window.OOI18N && OOI18N.current()) || "en";
        const r = await fetch("/api/docs/" + slug + "?lang=" + encodeURIComponent(lang));
        if (!r.ok) throw new Error(String(r.status));
        const raw = await r.text();
        const served = r.headers.get("X-OO-Doc-Lang") || "en";
        const englishOnly = r.headers.get("X-OO-Doc-English-Only") === "1";
        // The figure needs the English document to count against: one more local read, only when a draft was served.
        let total = null;
        if (served !== "en") {
          try {
            const en = await fetch("/api/docs/" + slug + "?lang=en");
            if (en.ok) total = docSections(await en.text());
          } catch (_e) { total = null; }
        }
        if (gen !== _docGen) return;   // a newer load (another document, or this one in another language) owns the pane, the banner and _docRaw
        const language = (window.OOI18N && OOI18N.meta && OOI18N.meta.native) || lang;
        _docRaw = raw;
        _docBanner = docBannerHtml(lang, served, total == null ? null : docSections(raw), total, language, englishOnly);
        prose.innerHTML = _docBanner + mdToHtml(_docRaw);
        const at = anchor ? prose.querySelector("#" + (window.CSS && CSS.escape ? CSS.escape(anchor) : anchor)) : null;
        (at || prose).scrollIntoView({block: at ? "start" : "nearest"});
      }
      catch (e) {
        if (gen !== _docGen) return;
        _docRaw = ""; _docBanner = "";   // a failed load must not leave the previous document for the find box to redraw
        prose.innerHTML = '<div class="muted">Could not load this document.</div>';
      }
      const f = $("doc-find"); if (f && f.value) highlightProse(f.value);
    }
    // DEBOUNCED, so the scroll to the first match runs OUTSIDE the input event
    // (2026-09-27 re-walk H-3). Called straight from `oninput`, highlightProse's
    // scrollIntoView ran inside the keystroke; Chromium then revealed the focused
    // input's caret, which cancelled the page-level half of the scroll. A match in
    // prose survived (one page scroll, already under way), a match inside the wide
    // Security endpoint table did not (table first, then page: only the table step
    // landed), so a TYPED phrase lit a mark 1,800 px below the viewport while the
    // same phrase PASTED jumped to it. The pause also stops re-rendering the whole
    // Help body on every key.
    // A language switch re-opens the Help document in the new language, wherever the switch was made (the top bar, or Settings
    // while Help is not the visible tab: Help's loader runs once, so nothing else would): the banner names the language it was
    // built for. One local read per switch, and only once a document has been opened.
    document.addEventListener("oo:langchange", () => { if (_docSlug) openDoc(_docSlug); });
    let _docFindTimer = null;
    function filterDoc() {
      clearTimeout(_docFindTimer);
      _docFindTimer = setTimeout(_filterDocNow, 150);
    }
    function _filterDocNow() {
      _docFindTimer = null;
      if (!_docRaw) return;
      $("doc-prose").innerHTML = _docBanner + mdToHtml(_docRaw);   // the banner survives the find box re-render
      highlightProse($("doc-find").value);
    }
    function highlightProse(q) {
      q = (q || "").trim(); if (q.length < 2) return;
      const root = $("doc-prose");
      const rx = new RegExp("(" + q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "ig");
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const nodes = []; while (walker.nextNode()) nodes.push(walker.currentNode);
      let first = null;
      for (const n of nodes) {
        if (!rx.test(n.nodeValue)) continue;
        const span = document.createElement("span");
        span.innerHTML = esc(n.nodeValue).replace(rx, '<mark>$1</mark>');
        if (!first) first = span;
        n.parentNode.replaceChild(span, n);
      }
      if (first) first.scrollIntoView({block:"center", behavior:"smooth"});
    }

    // doc-heading-anchors (P1): the Help table of contents links to
    // #1-install--first-run etc, but headings rendered bare <h[n]> with no id
    // -- 103 headings, 0 anchorable, so every TOC click had nowhere to land.
    // slugifyHeading reproduces the convention the hand-written docs already
    // assume: strip markdown emphasis/code/link syntax to plain text, lower-
    // case, DELETE (not replace-with-space) any character that isn't a
    // Unicode letter/number/underscore/hyphen/space, then turn each SURVIVING
    // space into its own hyphen -- so a deleted char's two neighbouring
    // spaces both become hyphens and are never collapsed to one. Verified
    // against docs/USER_MANUAL.md's own #1-install--first-run (from "1.
    // Install & first run": the "." and "&" are deleted, the space on each
    // side of "&" survives, giving the double hyphen) and #30a-activity--the-
    // task-manager / #38-evidence--custody / #55a-...--the-one-real-ceiling,
    // the same pattern for "&" and an em dash. This is the real, if uneven,
    // GitHub-flavoured-markdown anchor behaviour; a few hand-written links
    // elsewhere in the docs were typed assuming the OTHER (collapsing)
    // convention and will not resolve either way -- see FIX_BRIEF verify notes.
    function slugifyHeading(raw) {
      let t = String(raw)
        .replace(/`([^`]+)`/g, "$1")
        .replace(/\*\*([^*]+)\*\*/g, "$1")
        .replace(/(^|[^*])\*([^*]+)\*/g, "$1$2")
        .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1");
      t = t.toLowerCase().replace(/[^\p{L}\p{N}_\- ]/gu, "");
      t = t.replace(/ /g, "-").replace(/^-+|-+$/g, "");
      return t || "section";
    }

    // Minimal, safe Markdown → HTML (escape first, then format). Handles
    // headings, lists, tables, code fences, blockquotes, rules and inline marks.
    function mdToHtml(md) {
      // A translated draft opens with an HTML comment naming what it is (tests/test_help_docs_translated.py requires one).
      // The reader's own banner already says it, in the reader's language, so the comment is for people editing the file
      // and is not drawn: rendered, it showed as a raw "<!-- ... -->" paragraph above the title (R677, 2026-11-13).
      md = String(md).replace(/^\s*<!--[\s\S]*?-->\s*/, "");
      const fences = [];
      const headingIds = new Map(); // per-document dedupe: repeat text -> slug, slug-1, slug-2...
      // a11y-help-scrollable-region: `.prose pre` and `.prose table` are declared
      // `overflow-x:auto`, and neither holds a focusable child, so a keyboard-only
      // reader could not scroll a wide code block or table at all — axe-core's
      // scrollable-region-focusable, serious. Measured 2026-09-09 across the eight
      // Help documents: 11 nodes (user-manual 3 · quickstart 6 · roadmap 2), every
      // one a <pre>. `tabindex="0"` is the rule's own remedy: the region becomes a
      // tab stop that arrow keys then scroll. Applied to <table> too — it carries
      // the same `overflow-x:auto` and only escapes the finding today because no
      // shipped doc has a table wide enough to overflow.
      md = md.replace(/```([\s\S]*?)```/g, (_, code) =>
        ` F${fences.push(`<pre tabindex="0"><code>${esc(code.replace(/^\n/, ""))}</code></pre>`) - 1} `);
      const inline = (t) => esc(t)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>")
        .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, txt, url) =>
          /^(https?:|\/|#)/.test(url) ? `<a href="${esc(url)}" ${url.startsWith("http") ? 'target="_blank" rel="noopener"' : ""}>${txt}</a>` : m);
      const lines = md.split("\n"), out = [];
      let i = 0;
      // help-md-linebreak-bug (P1): calling inline() PER RAW SOURCE LINE, before
      // joining lines together, made a **bold**/*em*/[link]() span whose markers
      // land on different wrapped source lines invisible to the per-line regex on
      // BOTH lines — and could make a dangling opening marker mis-pair with a
      // LATER, unrelated marker on the second line, producing a garbled, wrongly-
      // placed <strong>/<em> (reported in USER_MANUAL.md and the Ethics doc, ~64
      // unrendered spans). Joining the raw lines into ONE string per paragraph
      // BEFORE running inline() lets the regex see the whole span regardless of
      // which source line it was wrapped on.
      const flushPara = (buf) => { if (buf.length) out.push("<p>" + inline(buf.join(" ")) + "</p>"); };
      let para = [];
      while (i < lines.length) {
        const ln = lines[i];
        // A fence inside a list item is indented, so its placeholder line is too;
        // matching only the unindented form dropped that code as a stray "F0".
        const fence = ln.match(/^\s*F(\d+) $/);
        if (fence) { flushPara(para); para = []; out.push(fences[+fence[1]]); i++; continue; }
        if (/^\s*$/.test(ln)) { flushPara(para); para = []; i++; continue; }
        let m;
        if ((m = ln.match(/^(#{1,6})\s+(.*)$/))) { flushPara(para); para = [];
          const lvl = m[1].length;
          const base = slugifyHeading(m[2]);
          const n = headingIds.get(base) || 0; headingIds.set(base, n + 1);
          const id = esc(n === 0 ? base : `${base}-${n}`);
          out.push(`<h${lvl} id="${id}">${inline(m[2])}</h${lvl}>`); i++; continue; }
        if (/^\s*([-*_])\1{2,}\s*$/.test(ln)) { flushPara(para); para = []; out.push("<hr>"); i++; continue; }
        // table: header row + |---| separator
        if (ln.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[i + 1]) && lines[i + 1].includes("-")) {
          flushPara(para); para = [];
          const cells = (r) => r.replace(/^\s*\|?|\|?\s*$/g, "").split("|").map(c => c.trim());
          const head = cells(ln); i += 2;
          let body = "";
          while (i < lines.length && lines[i].includes("|") && !/^\s*$/.test(lines[i])) {
            body += "<tr>" + cells(lines[i]).map(c => `<td>${inline(c)}</td>`).join("") + "</tr>"; i++;
          }
          out.push(`<table tabindex="0"><thead><tr>${head.map(c => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table>`);
          continue;
        }
        if (/^\s*>\s?/.test(ln)) { flushPara(para); para = [];
          let q = []; while (i < lines.length && /^\s*>\s?/.test(lines[i])) { q.push(lines[i].replace(/^\s*>\s?/, "")); i++; }
          // Same cross-line fix as flushPara, but a blockquote's line breaks must
          // stay VISIBLE (unlike a paragraph's, which collapse to one space) — join
          // with a placeholder inline() can't possibly escape or match (esc() only
          // touches &<>"'), run inline() on the WHOLE joined string so a span
          // crossing a quoted line is seen as one contiguous string, THEN swap the
          // placeholder for a real <br> after escaping/formatting has already run.
          out.push("<blockquote>" + inline(q.join("\u0000")).replace(/\u0000/g, "<br>") + "</blockquote>"); continue; }
        if (/^\s*([-*+]|\d+\.)\s+/.test(ln)) { flushPara(para); para = [];
          const ordered = /^\s*\d+\.\s+/.test(ln); let items = [];
          const indentOf = (s) => s.match(/^\s*/)[0].length;
          while (i < lines.length && /^\s*([-*+]|\d+\.)\s+/.test(lines[i])) {
            // A wrapped item continues on the following lines that are MORE indented
            // than its own marker and are not a new marker (2026-09-26 click-through
            // J8: the manual's "never scheduled" bullet broke mid-sentence into a
            // stray paragraph). They join the item BEFORE inline(), for the same
            // cross-line reason as flushPara; a blank line, a new marker or a line
            // back at the marker's indent ends it.
            const markerIndent = indentOf(lines[i]);
            const buf = [lines[i].replace(/^\s*([-*+]|\d+\.)\s+/, "")]; i++;
            while (i < lines.length && !/^\s*$/.test(lines[i]) && !/^\s*F\d+ $/.test(lines[i])
                   && !/^\s*([-*+]|\d+\.)\s+/.test(lines[i]) && indentOf(lines[i]) > markerIndent) {
              buf.push(lines[i].trim()); i++;
            }
            items.push("<li>" + inline(buf.join(" ")) + "</li>");
          }
          const tag = ordered ? "ol" : "ul";
          out.push(`<${tag}>` + items.join("") + `</${tag}>`); continue; }
        para.push(ln); i++;
      }
      flushPara(para);
      return out.join("\n");
    }

    function humanBytes(n) {
      // One decimal above bytes. The unit's written form, the number's decimal mark and
      // the bidi isolate are _sizeText's (app-core.js), shared with _fmtBytes (P8).
      return _sizeText(n, (i) => (i ? 1 : 0));
    }

    // Boot: fetch the version once. The PILL is no longer painted from here --
    // api() paints it from every request's outcome (see _noteReachable), because
    // this function runs exactly once and a one-shot paint can never go red.
    async function loadHealth() {
      try {
        const h = await api("/api/health");
        $("version").textContent = "v" + h.version;
        if (typeof memoryStopNoticeOnce === "function") memoryStopNoticeOnce();
      } catch (e) { /* _noteReachable has already painted the pill honestly */ }
    }

    // -- Settings tab ------------------------------------------------------- //
    // Local UI preferences. DEFAULT_LIMIT feeds the search; the theme is applied by
    // the appearance engine above (applyUi / applyThemeAttr).
    let DEFAULT_LIMIT = 50;
    const _media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
    // Real on-disk DB size (main+wal+shm), refreshed by loadSettings from
    // /api/database/stats; feeds vacuumNow's honest size-gate estimate (DB-10 §1.4).
    let _dbFileBytes = null;
    // The Reclaimable-space figure is written once, by loadSettings at boot -- which can
    // run before the locale map has loaded (the race i18n.js's `ready` documents), and a
    // language switch repaints nothing of it. Measured in Chromium (P8): after a full
    // reload in French it still read "0 B". So the figure is kept, and re-drawn when the
    // map is ready and on every switch. `undefined` = not read yet (the "—" stays).
    let _dbReclaimBytes;
    function _paintReclaim() {
      const el = $("vacuum-reclaim");
      if (!el || _dbReclaimBytes === undefined) return;
      el.textContent = _dbReclaimBytes == null ? "—" : _fmtBytes(_dbReclaimBytes);
    }
    document.addEventListener("oo:langchange", _paintReclaim);
    if (window.OOI18N && OOI18N.ready && OOI18N.ready.then) OOI18N.ready.then(_paintReclaim).catch(() => {});

    // --- Ollama BINARY installer (Settings → AI) ------------------------------ //
    // The missing half of model management (maintainer 2026-06-20: "can't find the
    // AI installer"). Shown only when Ollama is NOT already installed. Prepare =
    // download + VERIFY the OFFICIAL installer against GitHub's attested checksum
    // (a clearnet network action via the guarded factory → the ONE consent, #14);
    // then run it here when elevation needs no password, else show the verified
    // command to paste into a terminal. Elevation is always explicit, never hidden.
    let _ollamaInstalling = false;
    let _ollamaPrepared = null;     // the installer this page prepared and shows: what a refresh draws again
    let _ollamaKeep = false;        // the box says something a refresh must not erase
    async function loadOllamaInstall() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("llm-install-box"); if (!box) return;
      if (_ollamaInstalling) return;  // don't clobber an in-progress run's output
      let s;
      try { s = await api("/api/llm/install/status"); }
      catch (e) { box.style.display = "none"; return; }
      if (_ollamaInstalling) return;  // a run that began while this read was out
      // What the box already says is kept until Ollama is there: the verified command to paste into a terminal, why the
      // download was refused, or the log of a run that failed. The set-up button and a finished run both refresh every
      // panel, and that refresh used to erase them the moment they appeared, leaving only the first button (field report
      // 2026-12-27).
      if (!s.ollama_present && _ollamaKeep && $("llm-install-detail")) {
        box.style.display = "";  // a read that failed had hidden it
        await showPreparedOllama(s);  // what is still missing may have changed: Recheck and the end of a run come here
        return;
      }
      _ollamaPrepared = null; _ollamaKeep = false;
      if (s.ollama_present) { box.style.display = "none"; box.innerHTML = ""; return; }
      const p = s.platform || {};
      box.style.display = "";
      // The panel is drawn bare and each of its lines is held on its own through ooLive (row 367): the prepare and run
      // steps write into #llm-install-detail and #llm-install-log inside it, and a hold on the whole box would be
      // dropped by the first of those writes. So the title, the lead and the action each follow a language switch.
      if (!p.scripted) {
        // macOS/Windows: honest pointer to the graphical installer, no fake auto-install.
        const url = p.download_url || "https://ollama.com/download";
        box.innerHTML = `<div class="panel" style="border-color:var(--accent)">` +
          `<strong id="llm-install-title"></strong>` +
          `<p id="llm-install-lead" class="muted" style="margin:6px 0"></p>` +
          `<a id="llm-install-link" href="${esc(url)}" target="_blank" rel="noopener"></a></div>`;
        ooLive($("llm-install-title"), () => t("Install Ollama"));
        // the platform's own reason, as the server wrote it
        ooLive($("llm-install-lead"), () => p.reason || t("Download and run the official installer for your system, then return here."));
        ooLive($("llm-install-link"), () => t("Open ollama.com/download ↗"));
        return;
      }
      box.innerHTML = `<div class="panel" style="border-color:var(--accent)">` +
        `<strong id="llm-install-title"></strong>` +
        `<p id="llm-install-lead" class="muted" style="margin:6px 0"></p>` +
        `<button id="llm-install-prepare-btn" data-on-click="prepareOllamaInstall()"></button>` +
        `<div id="llm-install-detail" class="hint" style="margin-top:8px"></div>` +
        `<pre id="llm-install-log" style="display:none;max-height:220px;overflow:auto;background:var(--bg2);padding:8px;border-radius:6px;margin-top:8px;font:12px ui-monospace,monospace;white-space:pre-wrap"></pre></div>`;
      ooLive($("llm-install-title"), () => t("Install Ollama"));
      ooLive($("llm-install-lead"), () => t("Ollama is not installed yet. The app can download the official installer, verify its checksum against the publisher's attestation, and run it. Installing needs administrator rights and downloads over the clear internet (not this app's Tor proxy)."));
      ooLive($("llm-install-prepare-btn"), () => t("Download & verify the official installer"));
    }
    async function prepareOllamaInstall(opts) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const detail = $("llm-install-detail"); const btn = $("llm-install-prepare-btn");
      // The AI-install egress window, not full online: this needs a few
      // infrastructure hosts, not the whole catalogue, and must not start the
      // collector. Asked every time (R763), unless the setup chain already asked.
      if (!await ensureAiEgress(t("Download and verify the official Ollama installer (downloads over the clear internet)"),
        {alreadyAsked: !!(opts && opts.alreadyAsked)})) return;
      _ollamaPrepared = null; _ollamaKeep = true;
      if (btn) { btn.disabled = true; }
      // #llm-install-detail is drawn through ooLive/ooLiveHtml from what this step holds, so it follows a language
      // switch with no second download (row 367).
      if (detail) ooLive(detail, () => t("Downloading and verifying…"));
      let d;
      try { d = await api("/api/llm/install/prepare", {method: "POST"}); }
      catch (e) {
        const why = e.message;
        // Row 1127: a fixed refusal (the AI install window, airplane mode) is shown in the page's language.
        if (detail) ooLive(detail, () => ooLabelText(t("Could not prepare the installer"), (typeof ooServerText === "function" ? ooServerText(why) : why)));
        if (btn) { btn.disabled = false; btn.style.display = ""; }
        return;
      }
      if (btn) btn.style.display = "none";
      _ollamaPrepared = d;
      await showPreparedOllama();
    }
    async function showPreparedOllama(status) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const detail = $("llm-install-detail"), d = _ollamaPrepared; if (!detail || !d) return;
      // Show the verified version + checksum + how to run it. The checksum is the
      // publisher's own attestation we verified the bytes against — show it so the
      // user can cross-check; never present an unverified script.
      let st = status || {};
      if (!status) { try { st = await api("/api/llm/install/status"); } catch (_e) {} }
      // The staged script is gone: preparing it again is the only way on, so its button comes back.
      const btn = $("llm-install-prepare-btn");
      if (btn) { btn.style.display = st.platform && !st.staged ? "" : "none"; btn.disabled = false; }
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      // The programs the script itself refuses to start without, asked again on every draw: the person may just have installed one.
      const need = st.staged && st.staged.missing_tools ? st.staged : d;
      const missing = need.missing_tools || [];
      const pre = (cmd) => `<pre style="background:var(--bg2);padding:8px;border-radius:6px;font:12px ui-monospace,monospace;white-space:pre-wrap">${esc(cmd)}</pre>`;
      ooLiveHtml(detail, () => {
        const first = !missing.length ? "" :
          `<p class="card-caveat" style="margin:8px 0 2px">${esc(tf("The official installer needs programs this computer does not have: {tools}.", {tools: missing.join(", ")}))} ` +
          `${esc(need.missing_tools_command ? t("Install them first, in a terminal. This downloads from your system's own package servers, outside this app. Then click Recheck.") : t("Install them first, with your system's package manager. Then click Recheck."))}</p>` +
          (need.missing_tools_command ? pre(need.missing_tools_command) : "");
        const runNow = st.can_run_unattended && !missing.length
          ? `<button data-on-click="runOllamaInstall(${esc(JSON.stringify(d.path))})" style="margin-top:8px">${esc(t("Install now"))}</button>`
          : "";
        const manual = `<p class="muted" style="margin:8px 0 2px">${esc(st.can_run_unattended ? t("Or run it yourself in a terminal:") : t("Administrator rights are needed and the app cannot ask for your password. Run this in a terminal:"))}</p>` +
          pre(d.manual_command) +
          `<p class="hint" style="margin:4px 0">${esc(t("If it ends with an error about a graphics driver, Ollama itself may still be installed: click Recheck."))}</p>`;
        return `<div>${esc(t("Verified Ollama"))} <code>${esc(d.version)}</code> · SHA-256 <code>${esc((d.sha256||"").slice(0,16))}…</code></div>` +
          first + runNow + manual +
          `<p class="muted" style="margin-top:6px">${esc(t("After installing, click Recheck below."))} <button class="tiny secondary" data-on-click="recheckOllama()">${esc(t("Recheck"))}</button></p>`;
      });
    }
    async function runOllamaInstall(path) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const log = $("llm-install-log"); if (!log || _ollamaInstalling) return;  // a second click keeps the first run's log
      // The prepare step opened a window, but this is a SEPARATE click and the
      // window closes itself once nothing is running -- so an operator who reads
      // the checksum before pressing Install arrives here with no window and the
      // backend refuses (run_installer calls _check_online too). Re-ask rather
      // than fail: it is the same consent, and skipping it here was the one AI
      // entry point that could dead-end with no way back except going fully
      // online, which starts the collector.
      if (!await ensureAiEgress(t("Run the verified Ollama installer")) || _ollamaInstalling) return;
      _ollamaInstalling = true; _ollamaKeep = true;
      // The log is ONE list drawn by one render through ooLive (row 367): the installer's own lines as they came, and
      // this app's error and end lines in the page's language, so a switch mid-install redraws ours and keeps theirs.
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const entries = [];
      const draw = () => {
        ooLive(log, () => entries.map((x) => x.kind === "line" ? x.text + "\n"
          : x.kind === "error" ? "\n" + ooLabelText(t("Error"), (typeof ooServerText === "function" ? ooServerText(x.error) : x.error)) + "\n"
          : "\n" + (x.code !== 0 && x.present ? t("Ollama itself is installed. The installer stopped at a later, optional step, such as a graphics driver.") + "\n" : "") + (x.code === 0 ? t("Installation finished.") : tf("Installer exited with code {code}.", {code: String(x.code)})) + "\n").join(""));
        log.scrollTop = log.scrollHeight;
      };
      log.style.display = ""; draw();
      try {
        const resp = await fetch("/api/llm/install/run", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({path}),
        });
        if (resp.ok === false) {  // refused before it started (protected mode): the answer is one sentence, not a log
          const why = await resp.json().catch(() => ({}));
          throw new Error(typeof why.detail === "string" ? why.detail : "HTTP " + resp.status);
        }
        const reader = resp.body.getReader(); const dec = new TextDecoder(); let buf = "";
        let exitCode = null, present = false;
        const meter = /^[#=O\s-]*\d+([.,]\d+)?%$/;   // curl's progress bar: each step replaces the one before, as in a terminal
        for (;;) {
          const {value, done} = await reader.read(); if (done) break;
          buf += dec.decode(value, {stream: true});
          let nl;
          while ((nl = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, nl); buf = buf.slice(nl + 1);
            if (!line.trim()) continue;
            let o; try { o = JSON.parse(line); } catch (_e) { continue; }
            if (o.event === "line") {
              const last = entries[entries.length - 1];
              if (last && last.kind === "line" && meter.test(last.text) && meter.test(o.text)) last.text = o.text;
              else entries.push({kind: "line", text: o.text});
              draw();
            }
            else if (o.event === "error") { entries.push({kind: "error", error: o.error}); draw(); if (o.installed) toast(typeof ooServerText === "function" ? ooServerText(o.error) : o.error); }  // the box closes
            else if (o.event === "done") { exitCode = o.exit_code; present = !!o.ollama_present; }
          }
        }
        if (exitCode !== null) { entries.push({kind: "end", code: exitCode, present}); draw(); }  // stopped or refused: the error above is the end
        // The box closes once Ollama is there, so what the log says about the rest is said again where it stays.
        if (exitCode && present) toast(t("Ollama itself is installed. The installer stopped at a later, optional step, such as a graphics driver."));
      } catch (e) {
        entries.push({kind: "error", error: e.message}); draw();
      } finally {
        _ollamaInstalling = false;
        recheckOllama();
      }
    }
    function recheckOllama() {
      loadLlmHealth(); loadOllamaInstall(); loadLlmModels();
      // The fused setup box's plan is now stale by construction -- a backend that
      // just appeared removes a step from it.
      if (typeof loadAiSetup === "function") loadAiSetup();
      // Same reason: the model catalogue's download button is blocked while its
      // backend is absent, and Ollama just stopped being absent.
      if (typeof loadModelCatalog === "function") loadModelCatalog();
    }

    // The default-model install block. Shared so it renders in BOTH panel states --
    // notably the Ollama-not-running one, where installing the default model is the
    // whole point. Kept SEPARATE from the suggested-models table on purpose: that
    // table is the dated, verified catalog, and this entry carries its own licence
    // provenance, which is shown here rather than only in the confirm dialog so the
    // user reads it before clicking, not after.
    // Drawn bare, then each part held on its own (row 367): #llm-default-model is repainted by _paintDefaultModel,
    // so the box around it is never held as a whole.
    function _miniBlockHtml(d) {
      const mini = d && d.ministral && d.ministral.tag ? d.ministral : null;
      if (!mini) return "";
      // The artifact + mechanism are filled in by _paintDefaultModel from
      // /api/llm/default-model, which resolves WHICH backend will actually serve.
      // Rendered as a placeholder first so the block exists even if that call fails,
      // rather than silently vanishing.
      return `<h3 id="llm-default-model-h" style="margin:14px 0 4px"></h3><div id="llm-default-model"></div>`;
    }
    function _miniBlockHold() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      ooLive($("llm-default-model-h"), () => t("Default model"));
      _dmRender = null;
      const host = $("llm-default-model");
      if (host) ooLiveHtml(host, () => `<p class="muted">${esc(t("Checking which backend will be used…"))}</p>`);
    }

    // Paint the default-model block from the SERVER's plan. The two backends download
    // differently -- Ollama pulls an image with real byte progress, vLLM fetches the
    // weights when its server starts -- so the button says which one it is about to do
    // instead of implying a single uniform "download".
    //
    // The reads and the drawing are split (row 367): this reads the plan, the catalogue and the vLLM job once, and
    // _defaultModelHtml draws them through ooLiveHtml, so a language switch redraws the block with no request.
    // `_dmStarting` is a download being started from the block's own button: the render draws that button as
    // "Starting…" and disabled, so nothing writes inside the held block.
    // `_dmFresh` marks the draw that follows a new read: that one shows what the server says is in use; a redraw from
    // what is already held (a language switch, the Starting… button) keeps the operator's pick on the page.
    let _dlModelPoll = null, _dmRender = null, _dmStarting = false, _dmFresh = false;
    function _dmRedraw() {
      const host = $("llm-default-model");
      if (host && _dmRender) ooLiveHtml(host, _dmRender);
    }
    async function _paintDefaultModel() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("llm-default-model");
      if (!host) return;
      let p = null;
      try { p = await api("/api/llm/default-model"); }
      catch (e) {
        const why = e.message || e;
        _dmRender = null;
        ooLiveHtml(host, () => `<p class="muted">${ooLabelHtml(esc(t("Could not determine the default model")), esc(why))}</p>`);
        return;
      }
      // A PICKER OVER WHAT IS ACTUALLY DOWNLOADED (maintainer 2026-08-09: "replace the
      // bla bla about default model with a drop down menu with only the readily
      // downloaded models"). The list comes from the CATALOGUE, not from
      // /api/llm/models: the catalogue resolves `installed` per model against the
      // backend that will actually serve, so on a vLLM machine it answers about the
      // weight cache rather than about a stopped Ollama daemon.
      //
      // The prose that used to fill this block (the resolver's reason and its
      // mechanism note) has not been deleted -- it moved into the picker's hover,
      // which is where the layering convention puts a long explanation.
      let have = [], cur = null;
      try {
        const c = await api("/api/llm/models/catalog");
        have = (c.models || []).filter((m) => m.available && m.installed === true);
        cur = c.active || p.artifact;
      } catch (e) { /* fall through to the download line below */ }
      // A live line while the vLLM weights come down. The pull queue already has its
      // own live surface for the Ollama half, so this only fills the gap that existed
      // for vLLM -- where "download" used to mean "the server will fetch it later".
      let job = null;
      if (p.backend === "vllm" && p.installed !== true) {
        try {
          const st = await api("/api/llm/default-model/status");
          job = (st && st.job) || {};
          if (job.running) {
            clearTimeout(_dlModelPoll);
            _dlModelPoll = setTimeout(_paintDefaultModel, 3000);
          }
        } catch (e) { /* the block still renders without the live line */ }
      }
      _dmRender = () => _defaultModelHtml(p, have, cur, job);
      _dmFresh = true;
      ooLiveHtml(host, _dmRender);
    }
    function _defaultModelHtml(p, have, cur, job) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const already = p.installed === true;
      const fresh = _dmFresh;
      _dmFresh = false;
      let picker = "";
      if (have.length) {
        // a redraw keeps the model picked on the page; a new read (the 3 s poll, a reload) shows the server's own
        const live = $("llm-model-pick");
        const sel = !fresh && live && live.value ? live.value : cur;
        const opts = have.map((m) =>
          `<option value="${esc(m.artifact)}"${m.artifact === sel ? " selected" : ""}>` +
          `${esc(m.label)}${m.is_default ? " — " + esc(t("default")) : ""}</option>`).join("");
        picker =
          `<div class="row" style="gap:8px;align-items:center">` +
          `<label for="llm-model-pick" style="flex:0 0 auto;margin:0">${esc(t("Model in use"))}</label>` +
          `<select id="llm-model-pick" style="flex:1;max-width:420px"` +
          ` title="${esc(ooSaidText(p, "reason") + " " + (p.mechanism_note || ""))}"` +
          ` data-on-change="setActiveModel(this.value)">${opts}</select>` +
          `<span class="pill">${esc(p.backend)}</span></div>`;
      }

      const lines = [];
      if (picker) {
        lines.push(picker);
      } else {
        // Nothing downloaded yet, so there is nothing to choose BETWEEN -- the only
        // useful control is the one that gets you a first model.
        lines.push(
          `<p><code>${esc(p.artifact)}</code> <span class="muted">${esc(p.size || "")}</span>` +
          ` <span class="pill">${esc(p.backend)}</span>` +
          (already
            ? ` <span class="pill ok">${esc(t("Downloaded"))}</span>`
            : _dmStarting
              ? ` <button data-on-click="installDefaultModel(this)" disabled>${esc(t("Starting…"))}</button>`
              : ` <button data-on-click="installDefaultModel(this)">${esc(t("Download the default model"))}</button>`) +
          `</p>`,
          `<p class="hint">${ooSaidHtml(p, "reason")}</p>`);
        if (p.installed === null && !already) {
          lines.push(`<p class="hint">${esc(t("Whether it is already present here could not be read — downloading again is harmless."))}</p>`);
        }
      }
      if (job && job.running) {
        lines.push(`<p class="hint">${esc(t("Downloading…"))} ${esc((job.progress && job.progress.detail) || "")}</p>`);
      } else if (job && job.error) {
        lines.push(`<p class="card-caveat">${ooLabelHtml(esc(t("Download failed")), esc(job.error))}</p>`);
      }
      lines.push(`<p class="card-caveat">${ooLabelHtml(esc(t("Licence")), esc(p.license || ""))}. ${esc((p.caveats || []).join(" "))}</p>`);
      return lines.join("");
    }

    // ONE button for both backends. The server decides which artifact and how; this
    // only reports what it did, including the case where "download" means "the vLLM
    // server is now starting and fetching weights" rather than a queued pull.
    function installDefaultModel(btn) { return _installDefaultModel(btn, {}); }

    // `opts.confirmed` is set ONLY by the fused setup chain, which already took a
    // single consent naming this exact artifact and its size. Without it the
    // operator would be asked twice for the same bytes -- and a consent asked
    // twice teaches people to click through it.
    async function _installDefaultModel(btn, opts) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let p = null;
      try { p = await api("/api/llm/default-model"); }
      catch (e) { toast(ooLabelText(t("Could not determine the default model"), e.message || e), "err"); return; }
      // Consent BEFORE the bytes: this is multi-gigabyte clearnet traffic (the model
      // registry / Hugging Face), and it does NOT go through Tor. Stated with the real
      // artifact and size rather than a generic "download?".
      const ok = (opts && opts.confirmed) || confirm(
        t("Download the default model?") + "\n\n" +
        p.artifact + "  (" + (p.size || "?") + ", " + p.backend + ")\n\n" +
        t("This downloads over the clearnet — not through Tor.") + "\n" +
        (p.mechanism_note || "") + "\n\n" +
        (p.caveats || []).join("\n")
      );
      if (!ok) return;
      // Allow the install online WITHOUT starting the collector. Asked every time
      // (R763), except inside the setup chain, which asked once for all its steps
      // (opts.confirmed) and so is not asked again for the same bytes.
      if (!await ensureAiEgress(t("Download the default model (several GB over the clear internet)"),
        {alreadyAsked: !!(opts && opts.confirmed)})) return;
      // The button sits inside the held default-model block, so it is redrawn as "Starting…" by that block's render
      // rather than written into (row 367); the setup chain passes no button and the block says the same.
      _dmStarting = true; _dmRedraw();
      try {
        const r = await api("/api/llm/default-model/install", {method: "POST"});
        toast(r.action === "queued"
          ? t("Queued — it becomes the active model once downloaded.")
          : t("Downloading the weights. This takes a while the first time."));
        if (typeof _llmPullRefresh === "function") _llmPullRefresh();
        _aiPillSettle();
        _paintDefaultModel();
      } catch (e) {
        toast(ooLabelText(t("Download failed"), (typeof ooServerText === "function" ? ooServerText(e.message || e) : (e.message || e))), "err");
      } finally {
        _dmStarting = false; _dmRedraw();
      }
    }

    async function loadLlmModels() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("llm-models-box");
      if (!box) return;
      let d;
      // #llm-models-box is drawn through ooLiveHtml from this read (row 367). When Ollama is not answering it holds
      // #llm-default-model, which _paintDefaultModel repaints, so then its parts are held one by one instead.
      try { d = await api("/api/llm/models"); }
      catch (e) {
        const why = e.message;
        ooLiveHtml(box, () => `<p class="muted">${ooLabelHtml(esc(t("Model info unavailable")), esc(why))}</p>`);
        return;
      }
      if (!d.available) {
        // Ollama is not answering. This used to return HERE, which hid the Launch
        // control and the one-click model install in the EXACT state where they are
        // the only useful things on the panel (field report 2026-07-30: "I don't see
        // a download the default model"). The installed-models table genuinely cannot
        // be shown -- that truth comes from Ollama -- but the two ACTIONS can, so they
        // are rendered here instead of behind a state the user is trying to leave.
        // The in-panel "Start the local AI" button is GONE (maintainer review
        // 2026-07-31): the top-bar AI pill is the one start control, reachable
        // from every screen, and a second button beside it made two controls for
        // one action. Nothing is lost -- the sentence now POINTS AT the control
        // instead of duplicating it, which is also the only way a reader learns
        // the pill is clickable at all.
        ooLive(box, null);
        box.innerHTML = `<p id="llm-models-note" class="muted"></p>` + _miniBlockHtml(d);
        ooLive($("llm-models-note"), () => t("Ollama isn't running. Click the AI pill in the top bar to start it; your installed models appear here once it answers."));
        _miniBlockHold();
        _paintDefaultModel();
        return;
      }
      // A keyed frame with the size written by the one localised writer (Y9): this was
      // "15.5 GB RAM detected" in English in every locale. `total_ram_gb` is psutil's
      // total / 1024**3, the binary step `_sizeText` divides by, so the figure is unchanged.
      ooLiveHtml(box, () => _llmModelsHtml(d));
      _paintDefaultModel();
    }
    function _llmModelsHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const ram = d.total_ram_gb
        ? tf("{size} RAM detected", { size: _sizeText(d.total_ram_gb * 1073741824, (i, v) => (v % 1 ? 1 : 0)) })
        : t("RAM unknown");
      const active = d.active || d.default;   // the stored UI choice (Q10), else the default
      const installed = (d.installed || []).length
        ? `<table><tr><th>${esc(t("Installed model"))}</th><th>${esc(t("Size"))}</th><th>${esc(t("Updated"))}</th><th><span class="sr-only">${esc(t("Actions"))}</span></th></tr>` +
          d.installed.map(m => {
            const isActive = m.tag === active;
            const badge = isActive ? ` <span class="pill ok">${esc(t("active"))}</span>` : "";
            const setBtn = isActive ? "" : `<button class="tiny secondary" data-on-click="setActiveModel(${esc(JSON.stringify(m.tag))})">${esc(t("Set active"))}</button> `;
            return `<tr><td><code>${esc(m.tag)}</code>${badge}</td>` +
              `<td>${m.size_gb != null ? esc(_sizeText(m.size_gb * 1073741824, (i, v) => (v % 1 ? 1 : 0))) : ""}</td><td>${esc((m.modified || "").slice(0,10))}</td>` +
              `<td style="white-space:nowrap">${setBtn}<button class="tiny danger" data-on-click="removeModel(${esc(JSON.stringify(m.tag))})">${esc(t("Remove"))}</button></td></tr>`;
          }).join("") + "</table>"
        : `<p class="muted">${esc(t("No models installed yet — pull one below."))}</p>`;
      // THE "SUGGESTED MODELS" TABLE IS GONE (maintainer, 2026-08-04: "remove the
      // list of suggested models"). It was Ollama-only, hardware-annotated and dated
      // separately from the thing that replaced it -- the dual-backend catalogue
      // below (#llm-catalog-box), which resolves each model to the build the ACTIVE
      // backend can use and says which backends have one at all. Two lists of models
      // on one panel, disagreeing about which backend they meant, was most of what
      // made this tab hard to read.
      //
      // The one-click Ministral block goes with it: the catalogue marks the same
      // model as the default, in the same list, with the same download button.
      //
      // What stays here is the half that only Ollama can answer: what is ACTUALLY
      // installed right now, with set-active and remove.
      return `<p class="muted">${esc(ram)}.</p>` + installed;
    }
    async function setActiveModel(tag) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify({llm_model: tag})});
        toast(ooLabelText(t("Active model set"), tag)); loadLlmModels();
      } catch (e) { toast(ooLabelText(t("Could not set the active model"), t(e.message)), "err"); }  // a keyed refusal (R671) is translated
    }
    async function removeModel(tag) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Remove this model and free its disk space?") + "\n" + tag)) return;
      try {
        await api("/api/llm/remove", {method: "POST", body: JSON.stringify({model: tag})});
        toast(t("Removed") + " " + tag); loadLlmModels();
      } catch (e) { toast(ooLabelText(t("Remove failed"), e.message), "err"); }
    }
    function pullModelFromBox() {
      const el = $("llm-pull-tag"); if (!el) return;
      const tag = el.value.trim();
      if (tag) pullModel(tag);
    }
    // WHICH BACKEND'S ARTIFACT the operator is being asked for. The two are not
    // interchangeable -- an Ollama image and a Hugging Face repo -- so an example and a
    // link for the wrong one is worse than none: it reads as an instruction and ends in
    // a 404. Read from the server's own provisioning answer (what this machine will
    // serve with), never guessed from the shape of what they type.
    //
    // THE EXAMPLE IS NOT TYPED HERE. It comes from /default-model's own `artifact`,
    // which resolves through the dated MINISTRAL_AS_OF block — the same source the
    // registry's freshness check governs. A literal here would be a second copy of a
    // string the registry owns, and it is the copy an operator reads at the exact
    // moment they are pasting: an example that has drifted teaches the wrong string.
    const _CUSTOM_MODEL_HELP = {
      ollama: {
        label: "Ollama model tag",
        linkText: "ollama.com/library",
        href: "https://ollama.com/library",
        lead: "Your backend is Ollama, so it downloads images from the Ollama library. Browse them at",
        form: "Copy the tag exactly as the model page shows it, including the part after the colon — that part is the quantisation, and leaving it off gets you whichever build the library currently points at.",
      },
      vllm: {
        label: "Hugging Face repo id",
        linkText: "huggingface.co/models",
        href: "https://huggingface.co/models",
        lead: "Your backend is vLLM, so it downloads weights from Hugging Face. Browse them at",
        form: "Copy the repo id from the top of the model page — the owner/name pair, not the full URL. A gated repo will refuse the download until you have accepted its terms on Hugging Face.",
      },
    };

    async function loadCustomModelBox() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const intro = $("custom-model-intro");
      const label = $("custom-model-label");
      const input = $("llm-pull-tag");
      if (!intro && !label && !input) return;
      let backend = null, example = "";
      try {
        const d = await api("/api/llm/default-model");
        backend = d && d.backend;
        // The shipped model's identifier FOR THIS BACKEND, from the dated source.
        // Empty rather than invented if the server did not say: no placeholder at all
        // beats one that might be for the other backend.
        example = (d && d.artifact) || "";
      } catch (e) { backend = null; }
      const h = _CUSTOM_MODEL_HELP[backend];
      // The intro and the label are drawn through ooLive/ooLiveHtml from the backend this read found, so they follow a
      // language switch with no second read (row 367). The example is a model identifier, never translated.
      if (!h) {
        // No backend answer is its own state: filling in one backend's example on a
        // guess is how an operator ends up typing an Ollama tag into a vLLM field.
        if (intro) ooLive(intro, () => t("Set up the local AI first — until a backend is chosen, there is no telling which kind of model name to ask you for."));
        if (label) ooLive(label, () => t("Model name"));
        if (input) input.placeholder = "";
        return;
      }
      if (label) ooLive(label, () => t(h.label));
      if (input) input.placeholder = example;
      if (intro) {
        ooLiveHtml(intro, () =>
          esc(t(h.lead)) + ' <a href="' + esc(h.href) + '" target="_blank" rel="noopener">' +
          esc(h.linkText) + " \u2197</a>. " + esc(t(h.form)));
      }
    }

    // Pull a model: a NETWORK action over CLEARNET via the backend's own downloader
    // (NOT this app's Tor proxy), so it passes the ONE consent popup (ensureAiEgress,
    // invariant #14) and is refused under airplane mode (the backend enforces the kill
    // switch too). §2.C1: pulls are QUEUED (one at a time) + visible in the task
    // manager — clicking Download enqueues + gives instant feedback, never a frozen
    // button.
    //
    // ROUTED THROUGH /models/pull-custom rather than the Ollama pull queue directly:
    // that queue only speaks Ollama, so this field was dead on a GPU machine — which is
    // the machine class most likely to want a model of its own.
    let _llmPullPoll = null;
    // The same suffix rule as src/llm/remote_models.py is_cloud_name (Ollama's parseSourceSuffix): the part after the last ":" is
    // "cloud", ends in "-cloud" with no "/", or is "local" over a base that is cloud.
    function _ooIsCloudModel(name) {
      const raw = String(name || "").trim();
      const i = raw.lastIndexOf(":");
      if (i < 0) return false;
      const sufRaw = raw.slice(i + 1).trim(), suf = sufRaw.toLowerCase();
      if (suf === "cloud") return true;
      if (suf === "local") return _ooIsCloudModel(raw.slice(0, i));
      return !sufRaw.includes("/") && suf.endsWith("-cloud");
    }
    async function pullModel(tag) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!tag) return;
      // R671: an Ollama cloud model (a ":cloud" or "-cloud" tag) would send every prompt off this computer. Refused before the
      // consent popup, since going online would not make it acceptable; the server refuses it too.
      // Every line in #llm-pull-progress is drawn through ooLive from what this pull holds, so it follows a language
      // switch with no second request (row 367); the job's own progress words are the server's, shown as they came.
      const say = (render) => { const el = $("llm-pull-progress"); if (el) ooLive(el, render); };
      const sayHtml = (render) => { const el = $("llm-pull-progress"); if (el) ooLiveHtml(el, render); };
      if (_ooIsCloudModel(tag)) {
        say(() => t("That model runs on Ollama's cloud, not on this computer, so it is refused: the text you give it would leave the machine. Choose a local model."));
        return;
      }
      if (!await ensureAiEgress(t("Download a model you named (over the clear internet)"))) return;
      // instant feedback: "Queued: {tag}" through the reader's own label frame, the tag never translated (row 367)
      sayHtml(() => ooLabelHtml(esc(t("Queued")), `<span translate="no">${esc(tag)}</span>`));
      try {
        const r = await api("/api/llm/models/pull-custom",
          {method: "POST", body: JSON.stringify({identifier: tag})});
        // A REFUSAL IS AN ANSWER, not a silent no-op: the shape guard can tell an
        // operator they have pasted an Ollama tag into a vLLM field, and that sentence
        // is the whole value of the check.
        const refused = (r && r.refused) || [];
        if (refused.length) {
          say(() => refused.map((x) => (x.reason ? t(x.reason) : t("refused"))).join(" "));
          return;
        }
        const el = $("llm-pull-tag"); if (el) el.value = "";
        if (r && r.backend === "vllm") {
          // vLLM downloads through its own job, not the Ollama pull queue, so the
          // Ollama poller would sit on an empty queue and report nothing happening.
          await _followJob("/api/llm/models/install/status?backend=vllm", (m) => say(() => m));
          loadLlmModels();
        } else {
          _llmPullStartPoll();
        }
      } catch (e) { say(() => ooLabelText(t("Download failed"), (typeof ooServerText === "function" ? ooServerText(e.message) : e.message))); }
    }
    async function cancelPull(model) {
      try { await api("/api/llm/pull/cancel", {method: "POST", body: JSON.stringify({model})}); _llmPullRefresh(); }
      catch (e) { toast(e.message, "err"); }
    }
    function _llmPullStartPoll() {
      if (_llmPullPoll) clearInterval(_llmPullPoll);
      _llmPullRefresh();
      _llmPullPoll = setInterval(_llmPullRefresh, 1500);
    }
    async function _llmPullRefresh() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("llm-downloads"); if (!box) return;
      let s;
      try { s = await api("/api/llm/pull/status"); } catch (e) { return; }
      const active = s.active, queue = s.queue || [];
      if (!active && !queue.length) {
        box.style.display = "none"; ooLiveHtml(box, () => "");
        if (_llmPullPoll) { clearInterval(_llmPullPoll); _llmPullPoll = null; loadLlmModels(); }  // a finished pull now shows as installed
        return;
      }
      // Drawn through ooLiveHtml from this status answer, so it follows a language switch between polls (row 367).
      ooLiveHtml(box, () => _llmPullHtml(active, queue));
      box.style.display = "";
    }
    function _llmPullHtml(active, queue) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let html = `<h3 style="margin:0 0 6px">${esc(t("Downloads"))}</h3>`;
      if (active) {
        // No percentage while no bytes are being counted (reading the list, checking the files): the bar then runs without a figure.
        const pct = active.percent;
        const line = _framedText(active.status || "", active.detail_i18n, active.detail_vars, t);
        const size = pct == null ? "" : `${ooLtrIsolate(pct + "%")} · ${ooLtrIsolate(_fmtBytes(active.completed || 0) + " / " + _fmtBytes(active.total))} · `;
        html += `<div class="row" style="align-items:center;gap:8px;margin-bottom:4px">` +
          `<code>${esc(active.model)}</code> <span class="pill">${esc(t("Pulling"))}</span> ` +
          `<span class="${active.fetching_again ? "card-caveat" : "muted"}">${esc(size)}${esc(line)}</span>` +
          `<button class="tiny danger" data-on-click="cancelPull(${esc(JSON.stringify(active.model))})">${esc(t("Cancel"))}</button></div>` +
          `<progress ${pct == null ? "" : `value="${esc(String(pct))}"`} max="100" style="width:100%"></progress>`;
      }
      for (const m of queue) {
        html += `<div class="row" style="align-items:center;gap:8px;margin-top:4px">` +
          `<code>${esc(m)}</code> <span class="pill muted">${esc(t("Queued"))}</span>` +
          `<button class="tiny secondary" data-on-click="cancelPull(${esc(JSON.stringify(m))})">${esc(t("Cancel"))}</button></div>`;
      }
      return html;
    }

    // --- LLM behaviour & prompts (Settings → Models) --------------------------- //
    // The editable system prompts + keep-alive. Each box is PRE-FILLED with the
    // effective prompt — the saved override if any, else the built-in default — and
    // auto-sized to show the whole thing, so the operator edits the real text
    // (maintainer ask 2026-06-18). Saving a box whose text still equals the default
    // stores "" (= use the default), so provenance stays "default" vs "custom" honest;
    // the exact prompt used is recorded with every result. Saved via PUT /api/settings.
    let _llmPromptDefaults = {summary: "", translate: "", synthesis: ""};
    function _autoGrowPrompt(ta) {
      if (!ta) return;
      ta.style.height = "auto";
      ta.style.height = Math.min(ta.scrollHeight + 4, 640) + "px";  // fit content; cap so one box can't dominate
    }
    async function loadLlmPrompts() {
      if (!$("llm-keep-alive")) return;
      let d;
      // Ruling 14 (2026-07-31): ask for THIS language's built-in bodies, so the
      // editor's placeholders are the prompts that actually run rather than the
      // English ones a non-English operator would never see used.
      try { d = await api("/api/llm/prompts?lang=" + encodeURIComponent(_uiLangCode())); }
      catch (e) { return; }   // optional surface; the models box already reports Ollama state
      $("llm-keep-alive").value = d.keep_alive || "";
      $("llm-keep-alive").placeholder = d.keep_alive_default || "30m";
      const P = d.prompts || {};
      _llmPromptDefaults = {
        summary: (P.summary && P.summary.default) || "",
        translate: (P.translate && P.translate.default) || "",
        synthesis: (P.synthesis && P.synthesis.default) || "",
        ai_keywords: (P.ai_keywords && P.ai_keywords.default) || "",
      };
      for (const k of ["summary", "translate", "synthesis", "ai_keywords"]) {
        const ta = $("llm-prompt-" + k); if (!ta) continue;
        // Pre-fill with the effective prompt (override if set, else the default).
        ta.value = (P[k] && P[k].current) || _llmPromptDefaults[k];
        ta.placeholder = _llmPromptDefaults[k];          // the default, shown if cleared
        if (!ta._ooGrow) { ta.addEventListener("input", () => _autoGrowPrompt(ta)); ta._ooGrow = true; }
        _autoGrowPrompt(ta);                             // size to show the whole prompt
      }
    }
    function resetLlmPrompt(k) {
      // Restore the built-in default TEXT in the box (visible + editable). Saving a box
      // whose text equals the default stores "" (override cleared), so provenance stays
      // "default" — we never bake the default in as a fake "custom".
      const ta = $("llm-prompt-" + k); if (!ta) return;
      ta.value = _llmPromptDefaults[k] || "";
      _autoGrowPrompt(ta);
    }
    function copyLlmPrompt(k, btn) {
      const ta = $("llm-prompt-" + k); if (!ta) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // "Copied" is held through ooLive and then released, which puts the button's own label back (and lets the page's
      // walker translate it), so a switch in between redraws it and a second click never makes "Copied" the label (row 367).
      const done = () => {
        if (!btn) return;
        const n = (btn._ooCopied || 0) + 1;
        btn._ooCopied = n;
        ooLive(btn, () => t("Copied"));
        setTimeout(() => { if (btn._ooCopied === n) ooLive(btn, null); }, 1200);   // only the last click's timer releases it
      };
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(ta.value).then(done, () => { ta.select(); done(); });
        } else { ta.select(); if (document.execCommand) document.execCommand("copy"); done(); }
      } catch (e) { ta.select(); }
    }
    async function saveLlmBehaviour(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const status = $("llm-behaviour-status");
      // Send "" when the box still equals the default (override cleared → use the
      // default), else the operator's exact text — keeps provenance default-vs-custom honest.
      const _promptOut = (k) => {
        const ta = $("llm-prompt-" + k); const v = ta ? ta.value : "";
        return v.trim() && v.trim() !== (_llmPromptDefaults[k] || "").trim() ? v : "";
      };
      const body = {
        llm_keep_alive: ($("llm-keep-alive").value || "").trim() || "30m",
        llm_prompt_summary: _promptOut("summary"),
        llm_prompt_translate: _promptOut("translate"),
        llm_prompt_synthesis: _promptOut("synthesis"),
        llm_prompt_ai_keywords: _promptOut("ai_keywords"),
      };
      if (btn) btn.disabled = true;
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify(body)});
        if (status) ooLive(status, () => t("Saved."));   // follows a language switch (row 367)
        loadLlmPrompts();
      } catch (e) {
        const why = e.message;
        if (status) ooLiveHtml(status, () => `<span class="note err">${esc(why)}</span>`);
      } finally { if (btn) btn.disabled = false; }
    }

    // --- B15: OPT-IN local-LLM language detection for articles STILL unknown after the
    // offline detector. Writes a THIRD "AI-derived · unreliable" language class (ai_keyword
    // kind="language") — NEVER Article.language / detected_language. A cancellable background
    // job (also visible in the task manager) that (per the 2026-07-24 field-feedback ruling)
    // AUTO-STARTS itself in the background whenever there is work to do, so this panel's ONE
    // button just toggles "start" <-> "stop" and reflects whatever is already happening. ---- //
    // (The manual start/stop button and its runLangDetect/_paintLangDetectButton were removed in row 367: the
    // button left the page on 2026-08-04, when the background-AI checkbox became the one control, and nothing called
    // them. The poll below stays: it keeps the count's status line live.)
    let _langDetectPolling = false;
    // #langdetect-status: the count, then the poll's lines, each drawn through ooLiveHtml (row 367) inside a span that
    // carries the count's hover (a title is an attribute, so the render draws it), so both follow a language switch.
    let _langDetectCount = null;   // null = not read yet: no hover
    function _langDetectSay(render) {
      const el = $("langdetect-status");
      if (!el) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      ooLiveHtml(el, () => {
        const n = _langDetectCount;
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        // a labelled count, never a number welded to "article(s)" (row 367)
        const tip = n == null ? "" : n ? tf("Articles still in an unknown language after the offline detector: {n}.", {n: String(n)})
          : t("No articles are missing a language — nothing to detect.");
        return tip ? `<span title="${esc(tip)}">${esc(render())}</span>` : esc(render());
      });
    }
    async function pollLangDetect() {
      if (_langDetectPolling) return;
      _langDetectPolling = true;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      // Every line is drawn through _langDetectSay from what this poll read, so it follows a language switch between
      // polls (row 367). The job's own detail is the server's words, escaped as text.
      const say = _langDetectSay;
      let fails = 0;
      try {
        for (;;) {
          let s;
          // JOB-STATE-AS-TRUTH: a dropped status poll never reads as failure while the job runs.
          try { s = await api("/api/ai/detect-language/status"); fails = 0; }
          catch (_e) {
            if (++fails > 30) { say(() => t("Lost contact with the job — see the task manager.")); break; }
            say(() => t("Connection hiccup — retrying…"));
            await new Promise((r) => setTimeout(r, Math.min(2000 * fails, 8000))); continue;
          }
          const st = s.state, p = s.progress || {}, res = s.result || {};
          if (st === "running") {
            // escaped ONCE, by _langDetectSay: esc() here as well showed an "&" as "&amp;"
            const line = `${p.done || 0}/${p.total || 0}` + (s.detail ? ` · ${s.detail}` : "");
            say(() => line);
            await new Promise((r) => setTimeout(r, 2000)); continue;
          }
          if (st === "done") {
            // Loopback, so airplane mode never stops it (the kill switch refuses only a
            // non-loopback model address): unavailable means not running, and saying
            // "or airplane mode" sent the reader online to fix a local problem.
            if (res.ran === false) say(() => t("The local model is unavailable: the local AI is not running."));
            // ONE keyed sentence, so each locale joins "Done." to its tally its own way:
            // welded with a Latin space it read "完成。 3 已标注" (2026-09-27 re-walk O-5).
            else say(() => tf("Done. {stored} labelled · {none} unclear · {total} scanned",
              { stored: fmtNum(res.stored || 0, 0), none: fmtNum(res.none || 0, 0), total: fmtNum(res.total || 0, 0) }));
          } else if (st === "cancelled") say(() => t("Cancelled."));
          // Row 1110: the scheduler's run stepped aside for an import; the keyed line the task manager shows too.
          else if (st === "paused") say(() => t("Paused while an import runs; it starts again with the next collection pass after the import."));
          else if (st === "error") say(() => ooLabelText(t("Failed"), s.error || ""));
          else if (s.last_run) {
            // Idle in THIS process, but a previous process's run left an honest trace
            // (§1 item 3 — the status line must stay honest about what happened after a
            // restart, not read as blank/never-run).
            const lr = s.last_run;
            if (lr.state === "error") say(() => ooLabelText(t("Last run failed"), lr.error || ""));
            else say(() => tf("Last run: {stored} labelled · {none} unclear · {total} scanned",
              { stored: fmtNum(lr.stored || 0, 0), none: fmtNum(lr.none || 0, 0), total: fmtNum(lr.total || 0, 0) }));
          } else say(() => "");
          break;
        }
      } finally { _langDetectPolling = false; }
    }
    async function loadLangDetectCount() {
      const el = $("langdetect-status");
      if (el) {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        try {
          const d = await api("/api/ai/detect-language/candidates");
          const n = d.candidates || 0;
          // Compact, because this now sits INSIDE the "Unknown languages" checkbox
          // label rather than under its own panel heading (2026-08-04: the standalone
          // section was redundant with the background-AI checkbox). The number is the
          // useful half -- it says whether ticking the box has anything to do -- and a
          // full sentence beside a checkbox reads as clutter. Empty when there is
          // nothing to detect, rather than a reassurance nobody asked for.
          _langDetectCount = n;
          _langDetectSay(() => (n ? `(${n})` : ""));
        } catch (e) { /* the count is a hint; leave it blank on error */ }
      }
      // Reflect reality: a job may already be running (auto-started in the background,
      // or by another tab) even though this panel was just opened.
      let s;
      try { s = await api("/api/ai/detect-language/status"); } catch (e) { return; }
      if (s.state === "running") pollLangDetect();
    }

    // --- Custom extractors (Settings → Models) — a managed list of user-defined AI
    // prompts (maintainer ask 2026-06-18). Each defines an output_kind (the metadata
    // type) + a prompt; results are stored as ai_keyword rows of that kind (the unified,
    // labelled "AI-derived · unreliable" store), never the trusted index. This surface
    // DEFINES/manages them (CRUD over /api/ai/prompts); running is from an analysis
    // window over a selection. -------------------------------------------------------- //
    const _ct = (s) => ((window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s);
    async function loadCustomPrompts() {
      const box = $("ai-prompts-list"); if (!box) return;
      let d;
      try { d = await api("/api/ai/prompts"); }
      catch (e) { box.textContent = ""; return; }   // optional surface
      const ps = (d && d.prompts) || [];
      if (!ps.length) { box.textContent = _ct("No custom extractors yet."); return; }
      box.innerHTML = "";
      for (const p of ps) {
        const row = document.createElement("div");
        row.className = "row";
        row.style.cssText = "gap:8px;align-items:center;padding:5px 0;border-bottom:1px solid var(--line)";
        const meta = document.createElement("div");
        meta.style.flex = "1";
        const bits = [esc(p.output_kind)];
        if (p.run_on_ingest) bits.push(_ct("auto on new articles"));
        if (!p.enabled) bits.push(_ct("disabled"));
        meta.innerHTML = `<b>${esc(p.label)}</b> <span class="hint">· ${bits.join(" · ")}</span>`;
        const edit = document.createElement("button");
        edit.className = "ghost tiny"; edit.textContent = _ct("Edit");
        edit.onclick = () => editCustomPrompt(p);
        const del = document.createElement("button");
        del.className = "ghost tiny"; del.textContent = _ct("Delete");
        del.onclick = () => deleteCustomPrompt(p.id);
        row.append(meta, edit, del);
        box.appendChild(row);
      }
    }
    function resetCustomPromptForm() {
      for (const [id, v] of [["ai-prompt-id", ""], ["ai-prompt-label", ""],
                             ["ai-prompt-kind", ""], ["ai-prompt-text", ""]]) {
        if ($(id)) $(id).value = v;
      }
      if ($("ai-prompt-oningest")) $("ai-prompt-oningest").checked = false;
      if ($("ai-prompt-enabled")) $("ai-prompt-enabled").checked = true;
      if ($("ai-prompt-form-title")) $("ai-prompt-form-title").textContent = _ct("Add a custom extractor");
      if ($("ai-prompt-status")) $("ai-prompt-status").textContent = "";
      _autoGrowPrompt($("ai-prompt-text"));
    }
    function editCustomPrompt(p) {
      $("ai-prompt-id").value = p.id;
      $("ai-prompt-label").value = p.label || "";
      $("ai-prompt-kind").value = p.output_kind || "";
      $("ai-prompt-text").value = p.prompt_text || "";
      $("ai-prompt-oningest").checked = !!p.run_on_ingest;
      $("ai-prompt-enabled").checked = !!p.enabled;
      if ($("ai-prompt-form-title")) $("ai-prompt-form-title").textContent = _ct("Edit custom extractor");
      _autoGrowPrompt($("ai-prompt-text"));
      $("ai-prompt-label").focus();
    }
    async function saveCustomPrompt(btn) {
      const st = $("ai-prompt-status");
      const id = ($("ai-prompt-id").value || "").trim();
      const body = {
        label: ($("ai-prompt-label").value || "").trim(),
        output_kind: ($("ai-prompt-kind").value || "").trim(),
        prompt_text: ($("ai-prompt-text").value || "").trim(),
        run_on_ingest: !!($("ai-prompt-oningest") && $("ai-prompt-oningest").checked),
        enabled: !($("ai-prompt-enabled")) || $("ai-prompt-enabled").checked,
      };
      if (btn) btn.disabled = true;
      try {
        await api(id ? `/api/ai/prompts/${id}` : "/api/ai/prompts",
                  {method: id ? "PUT" : "POST", body: JSON.stringify(body)});
        if (st) st.textContent = _ct("Saved.");
        resetCustomPromptForm();
        loadCustomPrompts();
      } catch (e) {
        if (st) st.innerHTML = `<span class="note err">${esc(e.message)}</span>`;
      } finally { if (btn) btn.disabled = false; }
    }
    async function deleteCustomPrompt(id) {
      if (!confirm(_ct("Delete this extractor? This cannot be undone."))) return;
      try { await api(`/api/ai/prompts/${id}`, {method: "DELETE"}); loadCustomPrompts(); }
      catch (e) {
        const st = $("ai-prompt-status");
        if (st) st.innerHTML = `<span class="note err">${esc(e.message)}</span>`;
      }
    }

    async function loadSettings() {
      try {
        const s = await api("/api/settings");
        $("set-limit").value = s.default_result_limit;
        DEFAULT_LIMIT = s.default_result_limit;
        // The import checkpoint interval. Absent on an older server: leave the
        // control alone rather than writing a 1 the server never said, which would
        // then be POSTed back as an operator choice they did not make.
        const _ck = $("set-checkpoint-k");
        if (_ck && typeof s.import_checkpoint_k === "number") {
          _ck.value = s.import_checkpoint_k;
        }
        // The local "Customize" theme is authoritative; on first ever run, seed it
        // from the server preference so existing users keep their dark/light choice.
        if (!localStorage.getItem(UI_KEY)) {
          setTheme({dark:"ink", light:"light", system:"system"}[s.theme] || "ink");
        }
        syncThemeSelect();
        _syncRerunGuide();   // reflect the local one-time guide state in the toggle
      } catch (e) { toast(_failMsg("Could not load settings: {error}", e), "err"); }
      // LLM models load lazily when the dedicated Models subtab opens (showSetCat).
      // Backup support is backend-dependent; reflect reality, never assume.
      try {
        const st = await api("/api/database/stats");
        _dbReclaimBytes = st.reclaimable_bytes == null ? null : st.reclaimable_bytes;
        _paintReclaim();
        _dbFileBytes = (st.file && st.file.bytes != null) ? st.file.bytes : null;
      } catch (e) { /* the reclaim readout stays at its placeholder — no panel to report into */ }
      loadDumpLanguages();
      loadWikiDumps();
      loadFetchMode();
    }

    // -- Wikipedia offline baselines (lives in Settings) -------------------- //
    const _TIER_LABEL = {huge: "very large", large: "large", medium: "medium", small: "smaller"};
    let _wikiLangsFlat = [];   // flat [{code,name,autonym,tier}], cached (invariant #1: no continent groups)
    // NOTE: named loadDumpLanguages — a second loadWikiLanguages (the Wikipedia
    // tab's edition picker) is declared later and would override this one (the
    // exact bug behind "the download page can't show the languages").
    async function loadDumpLanguages() {
      const sel = $("dump-lang");
      if (!sel) return;
      try {
        const d = await api("/api/wiki/languages?scope=dumps");
        _wikiLangsFlat = d.languages || [];   // flat, UI-locales first (invariant #1)
        renderWikiLanguages();
        // The inline size estimates are bundled + DATED (no network probe). Show
        // the review date beside the picker so the estimate is honestly caveated.
        const asof = d.size_estimate_as_of;
        const note = $("dump-size-note"), asofEl = $("dump-size-asof");
        if (note && asof) { if (asofEl) asofEl.textContent = asof; note.hidden = false; }
      } catch (e) { /* picker is optional; leave the default option */ }
    }

    // Render the editions <select> as ONE flat list (invariant #1, amended
    // 2026-06-16: no continent optgroups — editions are language-based), filtered
    // by the type-to-filter box (matches name, autonym or code). The label leads
    // with the native name (autonym), the identifier per invariant #15. Keeps the
    // selection if it survives the filter; otherwise selects the first visible edition.
    // Exact per-edition dump sizes read from the dump host by the ONE consented
    // "Refresh exact sizes" action (app-map.js: refreshDumpSizes). Empty until
    // the operator asks, so the picker's default state stays zero-network.
    let _dumpExactSizes = {};

    function renderWikiLanguages() {
      const sel = $("dump-lang");
      if (!sel || !_wikiLangsFlat.length) return;
      const q = ($("dump-lang-filter")?.value || "").trim().toLowerCase();
      const cur = sel.value;
      const match = l => !q
        || l.code.toLowerCase().includes(q)
        || (l.name || "").toLowerCase().includes(q)
        || (l.autonym || "").toLowerCase().includes(q);
      const langs = _wikiLangsFlat.filter(match);
      const opt = l => {
        // Inline, instant size estimate (bundled + dated; never a network probe).
        // "~" + the dated caveat beside the picker keep it honestly an estimate.
        // An EXACT figure, once the operator has consented to read one, replaces
        // it and is marked "=" so the two are never confused: one is a bundled
        // estimate reviewed on a date, the other is what the host publishes now.
        const exact = _dumpExactSizes[l.code];
        const sz = (exact != null)
          ? ` · =${_fmtBytes(exact)}`
          : (l.size_estimate_bytes ? ` · ~${_fmtBytes(l.size_estimate_bytes)}` : "");
        return `<option value="${esc(l.code)}">${esc(l.autonym)} — ${esc(l.name)} (${esc(l.code)}, ${esc(_TIER_LABEL[l.tier]||l.tier)})${sz}</option>`;
      };
      sel.innerHTML = langs.length
        ? langs.map(opt).join("")
        : `<option value="" disabled>No edition matches “${esc(q)}”</option>`;
      // Restore prior selection if still visible; else fall back to the first option.
      if (cur && langs.some(l => l.code === cur)) sel.value = cur;
    }

    async function loadKeywordFilter() {
      try {
        const f = await api("/api/insights/filter");
        $("kf-minlen").value = f.min_length;
        $("kf-numeric").checked = !!f.drop_numeric;
        $("kf-builtin").checked = !!f.use_builtin_stopwords;
        $("kf-excluded").value = (f.excluded || []).join("\n");
      } catch (e) { /* leave defaults */ }
      loadBuiltinStoplist();  // populate the read-only built-in-stoplist count + view
    }

    // Show the built-in multilingual stoplist that does the bulk of the filtering
    // (read-only — it is curated + language-scoped; the toggle above turns it on/off).
    // Bounded + searchable so we never dump ~2,500 words at once.
    async function loadBuiltinStoplist() {
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const qEl = $("kf-builtin-q"), listEl = $("kf-builtin-list"), cEl = $("kf-builtin-count");
      if (!listEl) return;
      const q = (qEl && qEl.value || "").trim();
      try {
        const r = await api("/api/insights/filter/builtin?limit=500&q=" + encodeURIComponent(q));
        // fmtNum, NOT toLocaleString(): the maintainer's units/precision ruling is one
        // shared smart formatter app-wide, and it groups with a NARROW NO-BREAK SPACE
        // (U+202F, the SI convention) rather than the browser's locale separator.
        // toLocaleString() reads the BROWSER locale, which OOI18N never changes -- the
        // Chromium walk measured this line rendering "2,555" inside an otherwise
        // French panel whose sibling figures read "100 000".
        const num = (typeof fmtNum === "function") ? fmtNum : ((x) => String(x));
        if (cEl) cEl.textContent = num(r.total || 0, 0);
        const chips = (r.terms || []).map(w => `<span class="fam-chip" style="cursor:default">${esc(w)}</span>`).join("");
        const empty = !r.terms || !r.terms.length;
        // Drawn through ooLiveHtml from this answer, so the cap note and the empty line follow a
        // language switch with no second request (row 367).
        ooLiveHtml(listEl, () => empty
          ? `<span class="muted">${esc(q ? t("No built-in stopword matches that.") : t("No built-in stoplist."))}</span>`
          : (r.capped ? `<div class="muted" style="width:100%">${esc(TF("{n} matches — showing the first {shown}.", {n: num(r.matched, 0), shown: (r.terms || []).length}))} ${esc(t("Refine your search."))}</div>` : "") + chips);
      } catch (e) { ooLiveHtml(listEl, () => `<span class="muted">${esc(t("Could not load the stoplist."))}</span>`); }
    }

    async function saveKeywordFilter() {
      const body = {
        excluded: $("kf-excluded").value,
        min_length: Number($("kf-minlen").value),
        drop_numeric: $("kf-numeric").checked,
        use_builtin_stopwords: $("kf-builtin").checked,
      };
      try {
        const f = await api("/api/insights/filter", {method: "PUT", body: JSON.stringify(body)});
        $("kf-excluded").value = (f.excluded || []).join("\n");
        $("kf-result").innerHTML = `<span class="pill ok">saved</span> ${f.excluded.length} excluded term(s), min length ${f.min_length}.`;
        toast("Keyword filter saved.");
      } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
    }

    // -- Settings -> Cards: every Lead producer, by family (PR-7, rulings 1/2/3). --
    //    Reads the catalog endpoint, which carries each tunable's SAFE RANGE, the
    //    plain-language impact of moving it, and -- where a bound exists to stop an
    //    underpowered claim -- the reason for that bound. Nothing here ranks or
    //    scores a producer; these are the thresholds each already applied.
    //    The form is drawn through ooLiveHtml (row 367), so a language switch redraws it with no request. A redraw
    //    starts from the form AS IT STANDS (_cardFormState): what was ticked or typed and not saved yet, and which
    //    sections were open, are kept; only a fresh read of the catalogue draws the stored values.
    let _cardCat = null, _cardFresh = false;
    async function loadCardCatalog() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const host = $("cards-host"); if (!host) return;
      try { _cardCat = await api("/api/settings/cards"); }
      catch (e) {
        ooLiveHtml(host, () => `<div class="muted">${esc(t("Could not load the Leads catalogue."))}</div>`);
        return;
      }
      renderCardCatalog();
    }
    function _cardKey(prod, key) { return prod + "\u0000" + key; }
    function _cardFormState(host) {
      if (!host || !host.querySelector || !host.querySelector(".card-fam")) return null;
      const st = {on: {}, val: {}, fam: {}, tune: {}};
      host.querySelectorAll(".card-on").forEach((cb) => { st.on[cb.value] = !!cb.checked; });
      host.querySelectorAll(".card-tune").forEach((row) => {
        const input = row.querySelector("input");
        if (input) st.val[_cardKey(row.dataset.prod, row.dataset.key)] = input.value;
      });
      host.querySelectorAll("details.card-fam").forEach((d) => { st.fam[d.dataset.fam] = !!d.open; });
      host.querySelectorAll(".card-prod").forEach((p) => {
        const d = p.querySelector("details.card-finetune");
        if (d) st.tune[p.dataset.prod] = !!d.open;
      });
      return st;
    }
    // the value the form shows for a tunable: the one typed and not saved yet, else the stored one
    function _cardVal(st, prod, tn) {
      const k = _cardKey(prod, tn.key);
      return st && Object.prototype.hasOwnProperty.call(st.val, k) ? st.val[k] : String(tn.value);
    }
    function _cardOn(st, p) { return st && Object.prototype.hasOwnProperty.call(st.on, p.name) ? st.on[p.name] : !!p.enabled; }
    function _cardTunableRow(prod, tn, st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const step = tn.kind === "float" ? "0.01" : "1";
      const value = _cardVal(st, prod, tn);
      const changed = Number(value) !== Number(tn.default);
      // The range is SHOWN, not just enforced: an operator should be able to read
      // the bounds without discovering them by being corrected.
      const range = `${ooLtrIsolate(tn.lo + "–" + tn.hi)}${tn.unit ? " " + esc(tn.unit) : ""}`;
      return `<div class="card-tune" data-prod="${esc(prod)}" data-key="${esc(tn.key)}">
        <label class="sl" for="ct-${esc(prod)}-${esc(tn.key)}">${esc(tn.label)}</label>
        <input id="ct-${esc(prod)}-${esc(tn.key)}" type="number" class="card-tune-in"
               value="${esc(value)}" min="${esc(String(tn.lo))}" max="${esc(String(tn.hi))}"
               step="${step}" data-default="${esc(String(tn.default))}">
        <span class="muted card-tune-range">${esc(t("safe range"))} ${range}</span>
        <button class="ghost tiny card-tune-reset" ${changed ? "" : "disabled"}
                data-on-click="cardResetTunable(${esc(JSON.stringify(prod))},${esc(JSON.stringify(tn.key))})"
                title="${esc(t("Put this back to the value the app ships with."))}">${esc(t("Reset"))}</button>
        <div class="hint card-tune-impact">${esc(tn.impact)}${
          tn.floor_reason ? ` <span class="card-tune-floor">${esc(tn.floor_reason)}</span>` : ""}</div>
      </div>`;
    }
    // RING 2 (S05-09 S4): each Lead's numeric fine-tuning is one layer deeper, never
    // removed. Open at Full; folded at Standard and Essentials, EXCEPT where a value
    // already differs from the one the app ships with -- a changed setting is never
    // tucked out of sight. saveCardSettings reads the rows wherever they sit.
    function _cardFineTune(p, st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] != null ? v[k] : m)));
      const changed = p.tunables.filter(tn => Number(_cardVal(st, p.name, tn)) !== Number(tn.default)).length;
      const depth = (typeof uiDepth === "function") ? uiDepth() : "full";
      const open = st && Object.prototype.hasOwnProperty.call(st.tune, p.name) ? st.tune[p.name] : (depth === "full" || changed > 0);
      const n = (typeof fmtNum === "function") ? fmtNum(p.tunables.length, 0) : String(p.tunables.length);
      return `<details class="card-finetune"${open ? " open" : ""}>
        <summary>${esc(tf("Fine-tune ({n})", {n}))}${changed ? ` <span class="muted">· ${esc(tf("{n} changed", {n: String(changed)}))}</span>` : ""}</summary>
        ${p.tunables.map(tn => _cardTunableRow(p.name, tn, st)).join("")}
      </details>`;
    }
    function renderCardCatalog() {
      const host = $("cards-host"); if (!host || !_cardCat) return;
      _cardFresh = true;   // a fresh read: the stored values, never what the older form held (its open families stay)
      ooLiveHtml(host, _cardCatalogHtml);
    }
    function _cardCatalogHtml() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const st = _cardFormState($("cards-host"));
      // a fresh read (or a depth change) draws the stored values and each fine-tune fold's default for the depth;
      // the families that were open stay open
      if (st && _cardFresh) { st.on = {}; st.val = {}; st.tune = {}; }
      _cardFresh = false;
      return (_cardCat.families || []).map(fam => {
        const on = fam.producers.filter(p => _cardOn(st, p)).length;
        const open = st && st.fam[fam.family] ? " open" : "";
        return `<details class="card-fam" data-fam="${esc(fam.family)}"${open}>
          <summary><span class="card-fam-t">${esc(t(fam.label))}</span>
            <span class="muted">— ${on}/${fam.producers.length} ${esc(t("on"))}</span></summary>
          ${fam.producers.map(p => `<div class="card-prod" data-prod="${esc(p.name)}">
            <label class="switch">
              <input type="checkbox" class="card-on" value="${esc(p.name)}" ${_cardOn(st, p) ? "checked" : ""}
                     data-on-change="cardSetEnabled(this)"> <b>${esc(p.label)}</b></label>
            <div class="hint card-prod-d">${esc(p.description)}</div>
            ${p.tunables.length ? _cardFineTune(p, st) : ""}
          </div>`).join("")}
        </details>`;
      }).join("") + `<div class="row" style="margin-top:10px;gap:8px">
        <button data-on-click="saveCardSettings()">${esc(t("Save Lead settings"))}</button></div>`;
    }
    function cardSetEnabled(cb) {
      const host = $("cards-host");
      if (!host || !_cardCat || !cb.closest(".card-fam")) return;
      // keep the family's "N/M on" counter honest as you click, before any save: the form is redrawn from itself
      // (the count is part of what a language switch redraws, so it is never written beside the render), and the
      // focus goes back to the box that was clicked.
      const name = cb.value;
      ooLiveHtml(host, _cardCatalogHtml);
      const again = Array.from(host.querySelectorAll(".card-on")).find((b) => b.value === name);
      if (again && typeof again.focus === "function") again.focus();
    }
    function cardResetTunable(prod, key) {
      const el = document.querySelector(`.card-tune[data-prod="${prod}"][data-key="${key}"] input`);
      if (!el) return;
      el.value = el.dataset.default;
      const btn = el.parentElement.querySelector(".card-tune-reset");
      if (btn) btn.disabled = true;
    }
    async function saveCardSettings() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const msg = $("cards-msg");
      const disabled = Array.from(document.querySelectorAll("#cards-host .card-on"))
        .filter(cb => !cb.checked).map(cb => cb.value);
      const settings = {};
      document.querySelectorAll("#cards-host .card-tune").forEach(row => {
        const input = row.querySelector("input");
        if (!input || input.value === "") return;
        (settings[row.dataset.prod] = settings[row.dataset.prod] || {})[row.dataset.key] =
          Number(input.value);
      });
      try {
        const s = await api("/api/settings", {method: "PUT", body: JSON.stringify(
          {cards_disabled: disabled, card_settings: settings})});
        // A value the backend had to pull into range is REPORTED here, never applied
        // in silence (ruling 3) -- the operator would otherwise believe a Lead runs
        // at a setting it does not have.
        // Drawn through ooLiveHtml from this answer, so it follows a language switch (row 367).
        const notes = s.clamped || [];
        if (notes.length) {
          ooLiveHtml(msg, () => `<span class="note warn">${esc(t("Some values were adjusted to stay in their safe range:"))}</span>` +
            notes.map(n => `<div class="hint">${esc(n.producer)} · ${esc(n.key)}${
              n.given !== undefined ? ` ${esc(String(n.given))} → ${esc(String(n.used))}` : ""} — ${ooSaidHtml(n, "reason")}</div>`).join(""));
        } else {
          ooLiveHtml(msg, () => `<span class="note ok">${esc(t("Lead settings saved."))}</span>`);
        }
        loadCardCatalog();   // re-read so the inputs show what is actually stored
      } catch (e) {
        ooLiveHtml(msg, () => `<span class="note err">${esc(_failMsg("Save failed: {error}", e))}</span>`);
      }
    }

    // THE IMPORT CHECKPOINT INTERVAL K (2026-09-07). Saved on its own rather than
    // folded into saveSettings(): that one belongs to the General panel and posts
    // the theme, and a durability knob in the Data panel must not be able to carry
    // an unrelated preference along with it. The backend applies only the fields it
    // is sent, so a one-field PUT is the whole convention here.
    async function saveImportCheckpointK(el) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const msg = $("set-checkpoint-k-msg");
      const k = Number(el.value);
      try {
        const s = await api("/api/settings", {
          method: "PUT", body: JSON.stringify({ import_checkpoint_k: k }),
        });
        // Read the STORED value back rather than trusting the input: the backend
        // refuses an out-of-range K loudly instead of clamping, and showing the
        // number it actually kept is what stops the control from claiming a
        // setting the server declined.
        el.value = s.import_checkpoint_k;
        // Drawn through ooLiveHtml, so the line follows a language switch (row 367).
        ooLiveHtml(msg, () => `<span class="note ok">${esc(t("Preferences saved."))}</span>`);
      } catch (e) {
        ooLiveHtml(msg, () => `<span class="note err">${esc(_failMsg("Save failed: {error}", e))}</span>`);
      }
    }

    async function saveSettings() {
      const body = {
        theme: $("set-theme").value,
        default_result_limit: Number($("set-limit").value),
        // NOT sent from here any more: Settings → Cards owns which Leads are on.
        // Reading it off checkboxes that no longer exist would post an EMPTY list
        // and silently wipe the operator's choices on every unrelated save — the
        // same lossy-overwrite shape the theme comment below guards against. The
        // backend applies only the fields it is sent (exclude_unset).
      };
      try {
        const s = await api("/api/settings", {method: "PUT", body: JSON.stringify(body)});
        DEFAULT_LIMIT = s.default_result_limit;
        // theme-select-lossy-overwrite (P1): only apply the General panel's 3-way
        // bucket if the user actually changed it HERE since it was last synced --
        // else every Save (of unrelated preferences) silently collapsed a named
        // Graphics theme (e.g. "midnight") down to its bucket's plain default.
        if ($("set-theme").value !== _lastSyncedThemeBucket) {
          setTheme({dark:"ink", light:"light", system:"system"}[$("set-theme").value] || "ink");
        }
        toast("Preferences saved.");
      } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
    }

    // DB-10 §1.4: a full VACUUM is unbounded synchronous work (proportional to
    // the whole file), so gate it on real size with an honest estimate — never
    // let a multi-GB corpus start a rebuild the user didn't know would take
    // minutes. Rate is the project's own measured whole-file rebuild cost
    // (~10-17 s/GB across corpus sizes) from the DB-10 §1b page-size A/B runs of
    // 2026-07-19/20. That bench was removed once it had answered its question
    // (Settings review 2026-07-31, ruling 6); the MEASUREMENT it produced is what
    // these two constants encode, and it stands on its own.
    const VACUUM_GATE_BYTES = 500 * 1000 * 1000; // 500 MB — below this, always fast
    const VACUUM_LO_S_PER_GB = 10, VACUUM_HI_S_PER_GB = 17;

    function _confirmVacuum() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_dbFileBytes == null) {
        // No cheap estimate available (e.g. non-SQLite backend) — a plain,
        // honest caveat still gates a corpus we can't size.
        return window.confirm(t("Compacting rewrites the whole database file and can take a while on a large corpus. Continue?"));
      }
      if (_dbFileBytes < VACUUM_GATE_BYTES) return true; // small enough to just run
      const gb = _dbFileBytes / 1e9;
      const lo = Math.round(gb * VACUUM_LO_S_PER_GB), hi = Math.round(gb * VACUUM_HI_S_PER_GB);
      const msg = t("Your database is about {size} — compacting typically takes roughly {lo}–{hi} seconds (measured on this project's own benchmark). It will pause writes for the duration. Continue?");
      const filled = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf(msg, {size: _fmtBytes(_dbFileBytes), lo, hi})
        : msg.replace("{size}", () => _fmtBytes(_dbFileBytes)).replace("{lo}", () => lo).replace("{hi}", () => hi);
      return window.confirm(filled);
    }

    async function vacuumNow() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!_confirmVacuum()) return;
      const btn = $("vacuum-btn"), out = $("vacuum-result");
      // Every line in #vacuum-result is drawn through ooLive/ooLiveHtml from what this run answered,
      // so it follows a language switch without compacting again (row 367).
      btn.disabled = true; ooLive(out, () => t("Compacting… this can take a while on a large corpus."));
      try {
        const r = await api("/api/database/vacuum", {method: "POST"});
        const freed = (r.bytes_reclaimed == null) ? "—" : _fmtBytes(r.bytes_reclaimed);
        // One keyed sentence: welded, zh read "压缩完成。 已释放空间： 1.2 GB" (re-walk O-5).
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
        const secs = (r.duration_ms / 1000).toFixed(1);
        // R785: space freed inside the database that the disk has not seen yet is its own line, never "freed".
        // A size that could not be read names no cause: the headline already shows "—".
        const pend = r.freed_not_yet_shrunk;
        const pending = (pend && pend.bytes > 0 && r.bytes_reclaimed != null) ? _fmtBytes(pend.bytes) : null;
        ooLiveHtml(out, () => esc(tf("Compacted. Space returned to the disk: {freed} · {secs} s", { freed, secs })) +
          (pending == null ? "" : `<div class="muted">${esc(tf(r.journal_mode === "wal"
            ? "{pending} freed inside the database is not yet back on the disk: on this store's write-ahead log that space returns only when a later checkpoint completes, such as the one the app attempts when it closes; a read still in progress or an abrupt stop can delay it."
            : "{pending} freed inside the database is not yet back on the disk. No cause has been measured for this store.",
            { pending }))}</div>`));
        _dbReclaimBytes = 0; _paintReclaim();
      } catch (e) {
        ooLive(out, () => ooLabelText(t("Compaction failed"), e.message));
      } finally { btn.disabled = false; }
    }

    // ---- R702: rebuild at the current storage settings (the library, and each separate store: R702 part 2) ---- //
    // The duration estimate is the project's own measurement (R702 bench, 2026-11-14). The copy alone:
    // 7-8 s per GB with the file in the page cache and 12-13 s per GB from a cold cache (encrypted 4 KiB
    // stores of 0.53 and 3.2 GB). The whole rebuild with its check (quick_check, a row count per table on
    // both files) on a 0.88 GB store with the app's schema: 19 s, about 21 s per GB, warm. Hence a range
    // of 15-35 s per GB: never a countdown.
    const REBUILD_LO_S_PER_GB = 15, REBUILD_HI_S_PER_GB = 35;
    let _rebuildWired = false, _rebuildPoll = null, _rebuildSt = null;
    // What the last click on Rebuild… was answered, until the job's own state says more: null, {starting: true} (the
    // start was taken) or {refused: message} (it was not). It was res.dataset.keep beside two writers of #rebuild-result;
    // now ONE render (_rbResultText) owns that line and draws it from this and _rebuildSt, so a language switch
    // redraws it with no request and never puts an older line back over a newer one (row 367).
    let _rebuildNote = null;
    // The kept files whose removal is in flight ("store\u0000name"): their Remove buttons stay disabled through a redraw.
    const _rbRemoving = new Set();
    function _rbT() { return (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s); }
    function _rbTf(s, v) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(s, v) : s.replace(/\{(\w+)\}/g, (_, k) => v[k]);
    }
    function _rbSettings(c) {
      const t = _rbT();
      if (!c) return "—";
      const kib = Math.round((c.page_size || 0) / 1024);
      return _rbTf("{kib} KiB pages", {kib: fmtNum(kib, 0)}) + " · " +
        (c.auto_vacuum === 2 ? t("space given back gradually") : c.auto_vacuum === 1 ? t("space given back at each save") : t("space kept until compacted"));
    }
    // The library's status line, from one status answer (a render: it never fetches).
    function _rbStatusText(st) {
      const t = _rbT();
      const running = (st.job || {}).state === "running";
      if (!st.supported) return t("There is no library file here to rebuild.");
      // While any rebuild runs the settings are not read (no connection may be open as the switch begins).
      if (!st.current && running) return t("A rebuild is running; the settings are read again once it has finished.");
      if (!st.current) return t("The library's settings could not be read, so a rebuild is not offered.");
      const now = _rbSettings(st.current), want = _rbSettings(st.target);
      let line = _rbTf("Now: {now}. A rebuild gives: {want}.", {now, want});
      if (!st.needed) line += " " + t("This library already has the current settings; nothing to rebuild.");
      const pf = st.preflight || {};
      if (st.needed && pf.sufficient === false) {
        line += " " + _rbTf("Not enough free space: the new file needs about {need} and the drive has {free}.",
          {need: _fmtBytes(pf.needed_bytes), free: _fmtBytes(pf.free_bytes)});
        if (pf.kept_copies_bytes) line += " " + _rbTf("Files earlier rebuilds kept take {kept}; you can remove them below.", {kept: _fmtBytes(pf.kept_copies_bytes)});
      } else if (st.needed && pf.sufficient == null) {
        line += " " + t("The free space on the library's drive could not be read, so it was not checked.");
      }
      return line;
    }
    // #rebuild-result: the job's own progress line (in the UI language through its keyed frame), else the refusal of the
    // last click, else the last rebuild's outcome, else "Rebuilding…" for a start that was taken. Drawn from _rebuildSt and
    // _rebuildNote only.
    function _rbResultText() {
      const t = _rbT(), st = _rebuildSt || {}, job = st.job || {}, N = _rebuildNote;
      if (job.state === "running") {
        const vars = Object.assign({}, job.detail_vars || {});
        if (vars.store) vars.store = t(vars.store);  // a separate store's name, from the store registry's own label
        return job.detail_i18n ? _rbTf(t(job.detail_i18n), vars) : t("Rebuilding…");
      }
      if (N && N.refused != null) return ooLabelText(t("The rebuild did not start"), N.refused);
      const L = st.last;
      if (L && L.outcome && L.store && L.store !== "library") {
        // A separate store's last rebuild: named, and "the store" where the library's lines say "the library".
        const lane = (st.lanes || []).find((x) => x.store === L.store);
        const store = t((lane && lane.label) || L.store);
        if (L.outcome === "rebuilt") return _rbTf("Last rebuild of {store} finished in {secs} s. The old file was kept as {name}.", {store, secs: fmtNum(L.seconds || 0, 1), name: L.kept_file || "—"});
        if (L.outcome === "stopped") return _rbTf("The last rebuild of {store} was stopped. The store is as it was.", {store});
        if (L.outcome === "declined") return ooLabelText(_rbTf("The last rebuild of {store} did not start", {store}), L.reason_text || L.reason || "");
        if (L.outcome === "failed") return ooLabelText(_rbTf("The last rebuild of {store} failed", {store}), L.failure || "") +
          (L.switched ? "" : " " + t("The store is as it was."));
      } else if (L && L.outcome) {
        if (L.outcome === "rebuilt") return _rbTf("Last rebuild finished in {secs} s. The old file was kept as {name}.", {secs: fmtNum(L.seconds || 0, 1), name: L.kept_file || "—"});
        if (L.outcome === "stopped") return t("The last rebuild was stopped. The library is as it was.");
        if (L.outcome === "declined") return ooLabelText(t("The last rebuild did not start"), L.reason_text || L.reason || "");
        if (L.outcome === "failed") return ooLabelText(t("The last rebuild failed"), L.failure || "") +
          (L.switched ? "" : " " + t("The library is as it was."));
      }
      return (N && N.starting) ? t("Rebuilding…") : "";
    }
    function _rbRemoveDisabled(store, name) { return _rbRemoving.has(store + "\u0000" + name) ? " disabled" : ""; }
    // Every line here is drawn through ooLive/ooLiveHtml from this status answer, so it follows a language switch with no
    // request (row 367); the 2 s poll re-takes each host with the newer answer.
    function _rbPaint(st) {
      const t = _rbT();
      _rebuildSt = st;
      const box = $("rebuild-status"), btn = $("rebuild-btn"), stop = $("rebuild-stop-btn"), kept = $("rebuild-kept");
      if (!box) return;
      const job = st.job || {};
      const running = job.state === "running";
      stop.style.display = running ? "" : "none";
      const pf = st.preflight || {};
      btn.disabled = !st.supported || !st.current || running || !st.needed || pf.sufficient === false;
      ooLive(box, () => _rbStatusText(st));
      if (running) _rebuildNote = null;  // a start that did go ahead replaces the refusal shown before it
      ooLive($("rebuild-result"), _rbResultText);
      // The files earlier rebuilds kept: name, size, date, and a Remove button each (Q-a).
      const list = st.kept_copies || [];
      ooLiveHtml(kept, () => list.length ? (
        `<div class="muted">${esc(t("Files earlier rebuilds kept (the library as it was before each rebuild):"))}</div>` +
        list.map((k) => `<div class="vr"><span>${esc(k.name)} · ${esc(_fmtBytes(k.bytes))} · ${esc(fmtDateTime(k.made_at))}</span>` +
          `<button class="secondary" data-rebuild-remove="${esc(k.name)}"${_rbRemoveDisabled("library", k.name)}>${esc(t("Remove"))}</button></div>`).join("")
      ) : "");
      _rbPaintLanes(st.lanes || [], running);
      if (running && !_rebuildPoll) _rebuildPoll = setInterval(loadRebuild, 2000);
      if (!running && _rebuildPoll) { clearInterval(_rebuildPoll); _rebuildPoll = null; }
    }
    // R702 part 2 (row 256): one block per separate store that has a file: its settings now and after, its own Rebuild button,
    // and the files its earlier rebuilds kept, each with a Remove button. Only a click starts a rebuild.
    function _rbPaintLanes(lanes, running) {
      const t = _rbT(), host = $("rebuild-lanes");
      if (!host) return;
      // Drawn through ooLiveHtml from this status answer, so it follows a language switch (row 367).
      ooLiveHtml(host, () => !lanes.length ? "" : `<div class="muted">${esc(t("Separate stores:"))}</div>` + lanes.map((L) => {
        const name = t(L.label || L.store);
        let line, can = false;
        if (!L.supported) line = t("This store has no file to rebuild.");
        else if (running) line = t("A rebuild is running; this store's settings are read again once it has finished.");
        else if (!L.current) line = t("This store's settings could not be read, so a rebuild is not offered.");
        else {
          line = _rbTf("Now: {now}. A rebuild gives: {want}.", {now: _rbSettings(L.current), want: _rbSettings(L.target)});
          const pf = L.preflight || {};
          if (!L.needed) line += " " + t("This store already has the current settings; nothing to rebuild.");
          else if (pf.sufficient === false) line += " " + _rbTf("Not enough free space: the new file needs about {need} and the drive has {free}.",
            {need: _fmtBytes(pf.needed_bytes), free: _fmtBytes(pf.free_bytes)});
          else if (pf.sufficient == null) line += " " + t("The free space on the store's drive could not be read, so it was not checked.");
          can = !!L.needed && pf.sufficient !== false;
        }
        const kept = (L.kept_copies || []);
        return `<div class="vr" style="flex-wrap:wrap;gap:6px"><span><strong>${esc(name)}</strong> · ${esc(line)}</span>` +
          `<button class="danger" data-rebuild-store="${esc(L.store)}"${(can && !running) ? "" : " disabled"}>${esc(t("Rebuild…"))}</button></div>` +
          (kept.length ? `<div class="muted">${esc(t("Files earlier rebuilds of this store kept (the store as it was before each rebuild):"))}</div>` +
            kept.map((k) => `<div class="vr"><span>${esc(k.name)} · ${esc(_fmtBytes(k.bytes))} · ${esc(fmtDateTime(k.made_at))}</span>` +
              `<button class="secondary" data-rebuild-remove="${esc(k.name)}" data-rebuild-store="${esc(L.store)}"${_rbRemoveDisabled(L.store, k.name)}>${esc(t("Remove"))}</button></div>`).join("") : "");
      }).join(""));
    }
    async function loadRebuild() {
      if (!_rebuildWired) {
        _rebuildWired = true;
        const b = $("rebuild-btn"), s = $("rebuild-stop-btn"), bk = $("rebuild-backup-btn"), kept = $("rebuild-kept");
        if (b) b.addEventListener("click", rebuildNow);
        if (s) s.addEventListener("click", rebuildStop);
        if (bk) bk.addEventListener("click", () => openUnifiedExport());
        if (kept) kept.addEventListener("click", (ev) => {
          const x = ev.target && ev.target.closest ? ev.target.closest("button[data-rebuild-remove]") : null;
          if (x) rebuildRemoveKept(x);
        });
        const lanesHost = $("rebuild-lanes");
        if (lanesHost) lanesHost.addEventListener("click", (ev) => {
          const x = ev.target && ev.target.closest ? ev.target.closest("button[data-rebuild-store]") : null;
          if (!x) return;
          if (x.dataset.rebuildRemove) rebuildRemoveKept(x);
          else rebuildStoreNow(x.dataset.rebuildStore);
        });
        const sec = document.querySelector('details[data-adv="safety"]');
        if (sec) sec.addEventListener("toggle", () => { if (sec.open) loadRebuild(); else if (_rebuildPoll) { clearInterval(_rebuildPoll); _rebuildPoll = null; } });
      }
      try { _rbPaint(await api("/api/database/rebuild", {polled: true})); }
      catch (e) { ooLive($("rebuild-status"), () => ooLabelText(_rbT()("Could not read the rebuild status"), e.message)); }
    }
    async function rebuildNow() {
      const t = _rbT(), st = _rebuildSt;
      if (!st || !st.needed) return;
      const gb = (st.bytes_in_use || 0) / 1e9;
      const lo = Math.max(1, Math.round(gb * REBUILD_LO_S_PER_GB)), hi = Math.max(1, Math.round(gb * REBUILD_HI_S_PER_GB));
      const about = _rbTf("The library holds about {size}; a rebuild typically takes roughly {lo}–{hi} seconds (measured on this project's own benchmark), plus any wait for work already in progress to finish. Collection and every other job wait while it runs.",
        {size: _fmtBytes(st.bytes_in_use || 0), lo: fmtNum(lo, 0), hi: fmtNum(hi, 0)});
      // The backup question first, and two separate answers: "I have one" is not the same consent as "go on without one". On the
      // no-backup path a reflexive OK lands on the backup export, never on the rebuild: going on without one takes a Cancel and
      // then an explicit OK on a dialog that says so.
      let answer = null;
      if (window.confirm(about + "\n\n" + t("Do you have a recent backup of this library? OK = yes, I have one. Cancel = I have none."))) answer = "have_backup";
      else if (window.confirm(t("Make a backup first? OK = open the backup export now. Cancel = go on without a backup."))) { openUnifiedExport(); return; }
      else if (window.confirm(t("Rebuild WITHOUT a backup? The old file is kept beside the new one until you remove it, but a backup is the copy that survives a failing disk. Cancel to stop here."))) answer = "no_backup_understood";
      if (!answer) return;
      _rebuildNote = null;
      $("rebuild-btn").disabled = true;
      try {
        await api("/api/database/rebuild", {method: "POST", body: JSON.stringify({backup_answer: answer})});
        _rebuildNote = {starting: true};
      } catch (e) {
        _rebuildNote = {refused: String((e && e.message) || "")};
      }
      ooLive($("rebuild-result"), _rbResultText);   // the one render of #rebuild-result
      loadRebuild();
    }
    async function rebuildStoreNow(store) {
      const t = _rbT(), L = ((_rebuildSt && _rebuildSt.lanes) || []).find((x) => x.store === store);
      if (!L || !L.needed) return;
      const gb = (L.bytes_in_use || 0) / 1e9;
      const lo = Math.max(1, Math.round(gb * REBUILD_LO_S_PER_GB)), hi = Math.max(1, Math.round(gb * REBUILD_HI_S_PER_GB));
      const about = _rbTf("{store} holds about {size}; a rebuild typically takes roughly {lo}–{hi} seconds (measured on this project's own benchmark). Collection and every other job wait while it runs. A store that is in use is not rebuilt: stop what uses it, then try again.",
        {store: t(L.label || store), size: _fmtBytes(L.bytes_in_use || 0), lo: fmtNum(lo, 0), hi: fmtNum(hi, 0)});
      // The same three questions as the library's, in the same order: a reflexive OK lands on the backup export, never on the rebuild.
      let answer = null;
      if (window.confirm(about + "\n\n" + t("Do you have a recent backup of this store? OK = yes, I have one. Cancel = I have none."))) answer = "have_backup";
      else if (window.confirm(t("Make a backup first? OK = open the backup export now. Cancel = go on without a backup."))) { openUnifiedExport(); return; }
      else if (window.confirm(t("Rebuild this store WITHOUT a backup? The old file is kept beside the new one until you remove it, but a backup is the copy that survives a failing disk. Cancel to stop here."))) answer = "no_backup_understood";
      if (!answer) return;
      _rebuildNote = null;
      try {
        await api("/api/database/rebuild", {method: "POST", body: JSON.stringify({backup_answer: answer, store})});
        _rebuildNote = {starting: true};
      } catch (e) {
        _rebuildNote = {refused: String((e && e.message) || "")};
      }
      ooLive($("rebuild-result"), _rbResultText);   // the one render of #rebuild-result
      loadRebuild();
    }
    async function rebuildStop() {
      const t = _rbT();
      const lane = _rebuildSt && _rebuildSt.running_store && _rebuildSt.running_store !== "library";
      try {
        await api("/api/jobs/rebuild-database/cancel", {method: "POST"});
        toast(lane ? t("Stopping the rebuild at the next safe point. The store stays as it was.")
          : t("Stopping the rebuild at the next safe point. The library stays as it was."), "ok");
      }
      catch (e) { toast(ooLabelText(t("Could not stop the rebuild"), e.message), "err"); }
      loadRebuild();
    }
    async function rebuildRemoveKept(btn) {
      const t = _rbT(), name = btn.dataset.rebuildRemove, store = btn.dataset.rebuildStore || "library";
      const ask = store === "library"
        ? _rbTf("Remove {name}? It is the library as it was before a rebuild; once removed it cannot be brought back except from a backup.", {name})
        : _rbTf("Remove {name}? It is the store as it was before a rebuild; once removed it cannot be brought back except from a backup.", {name});
      if (!window.confirm(ask)) return;
      const key = store + "\u0000" + name;
      _rbRemoving.add(key);   // a language switch redraws the list: the button stays disabled while this runs
      btn.disabled = true;
      try {
        const r = await api("/api/database/rebuild/remove-kept", {method: "POST", body: JSON.stringify({name, store, confirm: true})});
        toast(_rbTf("Removed. {size} freed.", {size: _fmtBytes(r.bytes || 0)}), "ok");
      } catch (e) {
        _rbRemoving.delete(key);
        toast(ooLabelText(t("Could not remove the file"), e.message), "err");
        // re-enable the button now on the page: a language switch may have redrawn the list mid-remove
        document.querySelectorAll("[data-rebuild-remove]").forEach((b) => {
          if (b.dataset.rebuildRemove === name && (b.dataset.rebuildStore || "library") === store) b.disabled = false;
        });
      }
      // After a removal the key is held until the reload has dropped the row, so a redraw from the older answer
      // in between still draws its button disabled.
      try { await loadRebuild(); } finally { _rbRemoving.delete(key); }
    }

    // Local fixity audit (B-2): re-hash the corpus vs the capture-time hash. Loud,
    // read-only; nothing is auto-fixed. Backend: /api/integrity/fixity.
    // Row 352 fix + R804 (row 353): the result is drawn from the LAST report kept in _fixityState, on
    // hosts index.html marks data-i18n-dyn, so a language switch repaints it (fixityRepaint, from the
    // oo:langchange listener) without re-hashing the corpus. A row with NO stored hash was never
    // checked: it is counted apart as not checkable, never as diverged and never as evidence of
    // tampering, and the computed hash the server returns for it is not shown (a hash computed now is
    // not a capture-time hash). With such rows present the verdict never reads "all match".
    let _fixityState = null;
    const _FIXITY_LIST_CAP = 200;
    // A no-hash row: the backend sends stored_hash null for an absent OR empty hash
    // (src/verification/fixity.py), and the UI treats absent, empty and blank alike. THAT test is the
    // guarantee the split rests on; the per-row reason is display text matched as an extra signal only,
    // so a rewording of it changes nothing here.
    function _fixityNoHash(m) {
      if (m && m.reason === "no stored hash recorded for this row") return true;
      return !m || m.stored_hash == null || String(m.stored_hash).trim() === "";
    }
    function _fixityPaint() {
      const st = _fixityState;
      const sum = $("fixity-summary"), res = $("fixity-result");
      if (!st || !sum || !res) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (st.kind === "checking") { sum.textContent = t("Checking…"); res.innerHTML = ""; return; }
      if (st.kind === "error") { sum.innerHTML = `<span class="note err">${esc(st.message)}</span>`; res.innerHTML = ""; return; }
      const r = st.report;
      // fmtNum, never toLocaleString(): the browser's locale is not the app's language.
      const n = (x) => fmtNum(x || 0, 0);
      const diverged = r.mismatched || 0, noHash = r.missing_hash || 0;
      sum.innerHTML =
        // "checked" counts only rows that HAD a hash to compare: the backend's `checked` also holds the
        // not-checkable rows, which beside "{n} not checkable" would contradict itself.
        `<b>${esc(tf("{n} checked", {n: n(Math.max(0, (r.checked || 0) - noHash))}))}</b> · ` +
        `<span class="pill ok">${esc(tf("{n} intact", {n: n(r.ok)}))}</span>` +
        (diverged ? ` · <span class="pill err">${esc(tf("{n} diverged", {n: n(diverged)}))}</span>` : "") +
        (noHash ? ` · <span class="pill warn">${esc(tf("{n} not checkable (no stored hash)", {n: n(noHash)}))}</span>` : "");
      const all = r.mismatches || [];
      // Row 356: each list draws at most _FIXITY_LIST_CAP rows; the backend's list is complete, so when
      // it is longer the line under it says how many are shown of how many -- never a silent cut.
      const capped = (list) => list.length > _FIXITY_LIST_CAP
        ? `<div class="hint">${esc(tf("Showing the first {shown} of {total}.", {shown: n(_FIXITY_LIST_CAP), total: n(list.length)}))}</div>` : "";
      const divergedAll = all.filter(m => !_fixityNoHash(m)), noHashAll = all.filter(_fixityNoHash);
      const rows = divergedAll.slice(0, _FIXITY_LIST_CAP).map(m =>
        `<div class="vr"><span>#${m.id} ${esc(m.title || m.url || "")}</span>` +
        `<b class="muted" title="${esc(ooSaidText(m, "reason"))}">${esc(String(m.stored_hash).slice(0, 12))} ≠ ${esc((m.computed_hash || "").slice(0, 12))}</b></div>`).join("");
      const missingRows = noHashAll.slice(0, _FIXITY_LIST_CAP).map(m =>
        `<div class="vr"><span>#${m.id} ${esc(m.title || m.url || "")}</span></div>`).join("");
      let html = "";
      // Each note follows its count, each list its own rows: a row the counts and the lists classify
      // differently is still shown, and the clean verdict needs both counts AND both lists empty.
      if (diverged) html += `<div class="note err">${esc(tf("{n} articles diverge from their capture-time hash — evidence of tampering or bit-rot. Nothing was changed.", {n: n(diverged)}))}</div>`;
      html += rows + capped(divergedAll);
      if (noHash) html += `<div class="note warn">${esc(tf("{n} articles have no capture-time hash, so they could not be checked. Nothing was changed.", {n: n(noHash)}))}</div>`;
      html += missingRows + capped(noHashAll);
      if (!diverged && !noHash && !rows && !missingRows) html = `<div class="note ok">${esc(t("All articles match their capture-time hash."))}</div>`;
      res.innerHTML = html;
    }
    function fixityRepaint() { _fixityPaint(); }
    async function runFixity(btn) {
      btn.disabled = true;
      _fixityState = {kind: "checking"}; _fixityPaint();
      try {
        const r = await api("/api/integrity/fixity");
        if (!r || typeof r !== "object") throw new Error(String(r));
        _fixityState = {kind: "done", report: r};
      } catch (e) { _fixityState = {kind: "error", message: e.message}; }
      finally {
        btn.disabled = false;   // first: a paint that throws must never leave the button dead
        _fixityPaint();
      }
    }

    // ---- Local .eml newsletter import (zero network; anonymised at ingest) ---- //
    // The anonymisation tally of a newsletter import or a mailbox pull: ONE keyed sentence,
    // so each locale writes its own colon and commas. Welded out of "Anonymisation:" and
    // "…redacted," pieces it read "匿名化： 3 处收件人痕迹已隐去， 2 …" in Chinese -- a
    // Latin space after each full-width mark (2026-09-27 re-walk O-5).
    function _nlAnonLine(tl) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const n = (x) => fmtNum(x || 0, 0);
      return tf("Anonymisation: {redacted} recipient echoes redacted, {stripped} known tracker parameters stripped, {flagged} tracker wrappers flagged.",
        { redacted: n(tl.recipient_redactions), stripped: n(tl.tracker_params_stripped), flagged: n(tl.trackers_flagged) });
    }
    async function importNewsletters(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const input = $("nl-files");
      if (!input || !input.files || !input.files.length) {
        toast(t("Choose one or more .eml files first."), "warn"); return;
      }
      btn.disabled = true;
      // #nl-result is drawn through ooLive/ooLiveHtml from what the import answered, so every
      // line in it follows a language switch without a second request (row 367).
      const out = $("nl-result");
      ooLive(out, () => t("Importing…"));
      const fd = new FormData();
      for (const f of input.files) fd.append("files", f);
      try {
        // Loopback POST — the endpoint opens ZERO external sockets (local import),
        // so this works in airplane mode and never needs the network-consent gate.
        const r = await fetch("/api/newsletters/import", { method: "POST", body: fd });
        if (!r.ok) throw new Error("HTTP " + r.status);
        const d = await r.json(), tl = d.tally || {};
        const n = (x) => fmtNum(x || 0, 0);
        ooLiveHtml(out, () =>
          `<b>${n(tl.stored)}</b> ${esc(t("imported"))} · ${n(tl.duplicate)} ${esc(t("duplicates skipped"))} · ` +
          `${n(tl.empty)} ${esc(t("empty"))}` +
          (tl.skipped_non_eml ? ` · ${n(tl.skipped_non_eml)} ${esc(t("not .eml"))}` : "") +
          (tl.skipped_oversize ? ` · ${n(tl.skipped_oversize)} ${esc(t("too large (use folder import)"))}` : "") +
          `<div class="muted" style="margin-top:5px">${esc(_nlAnonLine(tl))}</div>`);
        input.value = "";
        toast(t("Newsletters imported."), "ok");
        // Q1151: say where the articles WENT, immediately and on this same screen, in the
        // attach panel (which re-renders from _nlLastRun) rather than in the tally line above.
        _nlLastRun = tl;
        loadNewsletterAttach();
      } catch (e) {
        ooLiveHtml(out, () => `<span class="note err">${ooLabelHtml(esc(t("Import failed")), esc(e.message))}</span>`);
      } finally { btn.disabled = false; }
    }


    // ---- Q1151: the auto-attach ANNOUNCES itself, and stays undoable ---- //
    // The 2026-06-15 ruling pairs the silent write-path attach with an import UI that says
    // what it did and an undo for the automated placements. Both live here; neither is
    // behind a toggle, because moving a user's articles between sources without telling
    // them is exactly the thing the ruling refused to ship on its own.
    // The last import's own tally, kept so the panel can re-render it after a language
    // switch. Per-SESSION and deliberately not persisted: it describes one run the user just
    // watched, and a stale "this run" line on a later visit would be a small lie.
    let _nlLastRun = null;

    function _attachTallyHtml(tl) {
      if (!tl) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const n = (x) => fmtNum(x || 0, 0);
      const existing = tl.attached_existing || 0, fresh = tl.attached_new_source || 0;
      const refused = tl.attach_refused || 0;
      if (!existing && !fresh && !refused) return "";
      const parts = [];
      if (existing) parts.push(`<b>${n(existing)}</b> ${esc(t("filed under a publisher you already track"))}`);
      if (fresh) parts.push(`<b>${n(fresh)}</b> ${esc(t("filed under a new, DISABLED source for the sender's domain"))}`);
      // A refusal is a GAP, never a guess -- stated with the same weight as the attaches.
      if (refused) parts.push(`${n(refused)} ${esc(t("left in the import bucket (the sender could not be resolved without guessing)"))}`);
      return parts.join(" · ");
    }

    async function loadNewsletterAttach() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("nl-attach");
      if (!host) return;
      let d;
      // Loopback, read-only, zero network -- never ensureOnline-gated.
      try { d = await api("/api/newsletters/attach/summary"); } catch (e) { host.style.display = "none"; return; }
      // Row 788: the count ran out of time (or the server was busy). Not a zero and not an empty corpus: the panel says
      // "not counted" and keeps the Undo, which does not depend on the count.
      if (d && d.counted === false) {
        $("nl-attach-caveat").textContent = d.caveat ? t(d.caveat) : "";
        $("nl-attach-caveat").title = d.method ? t(d.method) : "";
        const nlBody = $("nl-attach-body"), nlLine = document.createElement("div");
        nlLine.textContent = ooLabelText(t("Automatically filed newsletters"), t("not counted"));  // text, not HTML
        nlBody.replaceChildren(nlLine);
        host.style.display = "";
        return;
      }
      if (!d || !d.attached) { host.style.display = "none"; return; }
      const n = (x) => fmtNum(x || 0, 0);
      const rows = (d.groups || []).map((g) =>
        `<div class="vr"><span>${esc(g.source_name || g.source_domain || "—")}` +
        `${g.source_enabled === false ? ` <span class="muted">${esc(t("disabled"))}</span>` : ""}</span>` +
        `<b title="${esc(ooLabelText(t("How this was decided"), (g.action || "") + (g.basis ? " · " + g.basis : "")))}">${n(g.articles)}</b></div>`
      ).join("");
      // The server sends these in English; the UI renders them through the i18n engine so a
      // caveat is never the one line on the screen the reader cannot read. (Informed consent
      // is not informed in a language you do not speak.) An API consumer still gets English.
      $("nl-attach-caveat").textContent = d.caveat ? t(d.caveat) : "";
      $("nl-attach-caveat").title = d.method ? t(d.method) : "";
      const lastRun = _attachTallyHtml(_nlLastRun);
      $("nl-attach-body").innerHTML =
        (lastRun ? `<div style="margin-bottom:6px">${lastRun}</div>` : "") +
        `<div>${ooLabelHtml(esc(t("Automatically filed newsletters")), `<b>${n(d.attached)}</b>`)}</div>${rows}`;
      host.style.display = "";
    }

    async function undoNewsletterAttach(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      if (!confirm(t("Move every automatically filed newsletter back to the import bucket? Newsletters you filed yourself are not touched, and re-importing the same .eml files runs the filing again."))) return;
      btn.disabled = true;
      try {
        // Loopback POST, zero network.
        const d = await api("/api/newsletters/attach/undo", { method: "POST" });
        const N = fmtNum(d.restored || 0, 0);
        // ONE keyed sentence with a plural, the count chosen by the engine (row 367: it was
        // welded, "N" + "newsletters moved back…", so "1 newsletters" in every language).
        const moved = () => tf("{n} newsletters moved back to the import bucket.", { n: N });
        toast(moved(), "ok");
        ooLiveHtml($("nl-result"), () =>
          // the count in bold: the first occurrence of the number in the chosen form
          esc(moved()).replace(esc(N), () => `<b>${esc(N)}</b>`) +
          ((d.sources_deleted || []).length
            ? `<div class="muted" style="margin-top:5px">${esc(ooLabelText(t("Removed the now-empty sources this filing had created"), d.sources_deleted.join(", ")))}</div>`
            : ""));
        _nlLastRun = null;  // the run it described has just been reversed
        await loadNewsletterAttach();
      } catch (e) {
        ooLiveHtml($("nl-result"), () => `<span class="note err">${esc(ooLabelText(t("Undo failed"), e.message))}</span>`);
      } finally { btn.disabled = false; }
    }

    // -- Local PDF-document import (mirrors the .eml importer; zero network) ----- //
    function _pdfTallyHtml(tl) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const n = (x) => fmtNum(x || 0, 0);
      let html = `<b>${n(tl.imported)}</b> ${esc(t("imported"))} · ${n(tl.duplicate)} ${esc(t("duplicates skipped"))} · ` +
        `${n(tl.skipped)} ${esc(t("skipped"))}`;
      if (tl.skipped_non_pdf) html += ` · ${n(tl.skipped_non_pdf)} ${esc(t("not PDF"))}`;
      // Row 1276 (R1125): a PDF stopped by a safety limit, or with pages that could not be read, is never imported
      // as a partial body; say how many, in the active language, and each file's reason below too (ooPdfReasonText).
      if (tl.refused_limit) html += `<div class="muted" style="margin-top:5px">${n(tl.refused_limit)} ${esc(t("refused by a safety limit, not imported"))}</div>`;
      if (tl.pages_unreadable) html += `<div class="muted" style="margin-top:5px">${n(tl.pages_unreadable)} ${esc(t("with pages that could not be read, not imported"))}</div>`;
      // OCR-derived documents are LOWER-TRUST (a scan Tesseract read) — flag them, never hide it.
      if (tl.ocr) html += `<div class="muted" style="margin-top:5px">${n(tl.ocr)} ${esc(t("read from a scan via OCR — may contain recognition errors; the original PDF is the source of truth"))}</div>`;
      // Surface WHY files were skipped (scanned / encrypted / mis-decoded) — honest, never hidden.
      const reasons = (tl.results || []).filter((r) => r.status === "skipped" && r.reason);
      if (reasons.length) {
        html += `<div class="muted" style="margin-top:5px">` +
          reasons.slice(0, 8).map((r) => {
            // Row 1276 (R1125): the PDF reader's own refusals are said in the active language; any other reason stays the server's words.
            const said = ooPdfReasonText(r.reason);
            return `${esc(r.filename || "")}: ${said ? esc(said) : ooSaidHtml(r, "reason")}`;
          }).join("<br>") + `</div>`;
      }
      return html;
    }
    async function importPdfs(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const input = $("pdf-files");
      if (!input || !input.files || !input.files.length) {
        toast(t("Choose one or more PDF files first."), "warn"); return;
      }
      btn.disabled = true;
      const out = $("pdf-result");   // drawn through ooLive/ooLiveHtml, so it follows a language switch (row 367)
      ooLive(out, () => t("Importing…"));
      const fd = new FormData();
      for (const f of input.files) fd.append("files", f);
      try {
        // Loopback POST — the endpoint opens ZERO external sockets (local import),
        // so this works in airplane mode and never needs the network-consent gate.
        const r = await fetch("/api/documents/pdf/upload", { method: "POST", body: fd });
        if (!r.ok) throw new Error("HTTP " + r.status);
        const d = await r.json(), tl = d.tally || {};
        ooLiveHtml(out, () => _pdfTallyHtml(tl));
        input.value = "";
        toast(t("PDFs imported."), "ok");
      } catch (e) {
        ooLiveHtml(out, () => `<span class="note err">${ooLabelHtml(esc(t("Import failed")), esc(e.message))}</span>`);
      } finally { btn.disabled = false; }
    }
    async function importPdfFolder(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const folder = ($("pdf-folder").value || "").trim();
      if (!folder) { toast(t("Enter a folder path on this machine."), "warn"); return; }
      btn.disabled = true;
      const out = $("pdf-folder-result");   // drawn through ooLive/ooLiveHtml (row 367)
      ooLive(out, () => t("Importing…"));
      try {
        const d = await api("/api/documents/pdf/import-folder", { method: "POST", body: JSON.stringify({ folder }) });
        const tl = d.tally || {};
        ooLiveHtml(out, () => _pdfTallyHtml(tl));
        toast(t("PDFs imported."), "ok");
      } catch (e) {
        ooLiveHtml(out, () => `<span class="note err">${ooLabelHtml(esc(t("Import failed")), esc(e.message))}</span>`);
      } finally { btn.disabled = false; }
    }

    // -- Remove imported newsletters (the "replace the faulty ones" loop) ------ //
    // -- Server-side .eml FOLDER import as a pausable job (§2.B; 20 GB+ sets) ---- //
    let _nlImportPoll = null;
    async function startFolderImport(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const folder = ($("nl-folder").value || "").trim();
      if (!folder) { toast(t("Enter a folder path on this machine."), "warn"); return; }
      btn.disabled = true;
      try {
        await api("/api/newsletters/import-folder", { method: "POST", body: JSON.stringify({ folder }) });
        _folderImportStartPoll();
      } catch (e) { toast(e.message, "err"); } finally { btn.disabled = false; }
    }
    async function folderImportAction(action, btn) {
      btn.disabled = true;
      try { await api("/api/newsletters/import-folder/" + action, { method: "POST" }); _folderImportRefresh(); }
      catch (e) { toast(e.message, "err"); } finally { btn.disabled = false; }
    }
    function _folderImportStartPoll() {
      if (_nlImportPoll) clearInterval(_nlImportPoll);
      _folderImportRefresh();
      _nlImportPoll = setInterval(_folderImportRefresh, 1500);
    }
    async function _folderImportRefresh() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const prog = $("nl-folder-progress"); if (!prog) return;
      let s;
      try { s = await api("/api/newsletters/import-folder/status"); } catch (e) { return; }
      const active = s.state === "running" || s.state === "paused";
      if (!active && _nlImportPoll) { clearInterval(_nlImportPoll); _nlImportPoll = null; }
      $("nl-folder-controls").style.display = active ? "" : "none";
      const bar = $("nl-folder-bar");
      if (bar) {
        // show the bar while a run is active OR just finished; honest determinate %
        bar.style.display = (active || s.state === "done") ? "" : "none";
        bar.value = s.percent || 0;
      }
      if ($("nl-folder-pause")) $("nl-folder-pause").style.display = s.state === "running" ? "" : "none";
      if ($("nl-folder-resume")) $("nl-folder-resume").style.display = s.state === "paused" ? "" : "none";
      const tl = s.tally || {};
      const stored = tl.stored || 0, duplicate = tl.duplicate || 0;
      // Each line is ONE keyed sentence drawn through ooLive/ooLiveHtml from this poll's answer, so
      // it follows a language switch; the "Done." line used to freeze, since the poll stops at done
      // (row 367). Welded, zh read "完成。 5 已导入，…" with a Latin space after the full-width mark.
      if (active) {
        const mins = (s.eta_seconds != null) ? Math.max(1, Math.round(s.eta_seconds / 60)) : null;
        ooLiveHtml(prog, () =>
          esc(tf("Importing… {pct} ({done}/{total}) · imported: {stored} · duplicates skipped: {duplicate}",
            { pct: ooLtrIsolate((s.percent || 0) + "%"), done: s.files_done, total: s.files_total, stored, duplicate })) +
          (s.state === "paused" ? ` (${esc(t("paused"))})` : (mins != null ? ` · ~${mins} ${esc(t("min left"))}` : "")));
      } else if (s.state === "done") {
        ooLive(prog, () => tf("Done. Imported: {stored} · duplicates skipped: {duplicate}.", { stored, duplicate }));
        if (typeof loadNewsletterRemoveCount === "function") loadNewsletterRemoveCount();
      } else if (s.state === "error") {
        ooLiveHtml(prog, () => `<span class="note err">${esc(s.error || t("failed"))}</span>`);
      } else { ooLive(prog, () => ""); }
    }

    // Restore is additive-only, so excluding newsletters from a backup never purges
    // the live corpus — this action does. The panel shows only when there's something
    // to remove; removal needs an explicit confirm and nudges "back up first".
    async function loadNewsletterRemoveCount() {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const panel = $("nl-remove-panel"), lab = $("nl-remove-count");
      if (!panel) return;
      try {
        const d = await api("/api/newsletters/imported-count");
        const n = d.count || 0;
        panel.style.display = n > 0 ? "" : "none";
        const N = fmtNum(n, 0);
        // ONE keyed sentence with a plural, drawn through ooLive so it follows a language switch (row 367).
        ooLive(lab, () => n > 0 ? tf("{n} imported newsletters in your corpus", { n: N }) : "");
      } catch (e) { panel.style.display = "none"; }
    }
    function downloadBackupFirst(btn) {
      // Route to the unified Export dialog (streams to a folder as volumes + parity —
      // NO size limit). The old in-browser single-file encrypted download hit AES-GCM's
      // ~2 GiB cap at real corpus size (the exact failure a 6 GB corpus hit live), so a
      // "back up first" nudge before a destructive action must use the always-works path.
      openUnifiedExport();
    }
    async function removeImportedNewsletters(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let n = 0;
      try { n = (await api("/api/newsletters/imported-count")).count || 0; } catch (e) {}
      if (!n) { toast(t("No imported newsletters to remove."), "warn"); loadNewsletterRemoveCount(); return; }
      const N = (x) => fmtNum(x || 0, 0);
      if (!confirm(t("Remove") + ` ${N(n)} ` +
          t("imported newsletters from your corpus? This cannot be undone except from a backup."))) return;
      btn.disabled = true;
      const out = $("nl-remove-result");   // drawn through ooLive/ooLiveHtml (row 367)
      ooLive(out, () => t("Removing…"));
      try {
        const d = await api("/api/newsletters/remove-imported",
          {method: "POST", body: JSON.stringify({confirm: true})});
        // One keyed sentence pair with the count dropped in, so each locale joins its
        // own two sentences: welded, zh read "…简报。 重新导入…" (re-walk O-5).
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
        ooLiveHtml(out, () =>
          esc(tf("{n} imported newsletters removed. Re-import the cleaned files to replace them.", {n: "\u0001"}))
            .replace("\u0001", () => `<b>${N(d.removed_articles)}</b>`));
        toast(t("Imported newsletters removed."), "ok");
        // The server's own words when every article is removed but the counts after it could not be refreshed (queue item 58).
        // A toast (it sets text, never markup), not a line in this panel: the count refresh below hides the panel once nothing
        // is left to remove, which is exactly when the note comes.
        if (d.note) toast(d.note, "warn");
      } catch (e) {
        ooLiveHtml(out, () => `<span class="note err">${esc(ooLabelText(t("Removal failed"), e.message))}</span>`);
        // ... and as a toast: the count refresh below hides this panel when it cannot read the count, and a damaged file can fail
        // the removal and that read together, so the words must not live only in the panel (the fresh read of queue item 58).
        toast(ooLabelText(t("Removal failed"), e.message), "err");
      } finally {
        btn.disabled = false;
        loadNewsletterRemoveCount();  // after a removal that stopped partway too: the count is what is left
      }
    }
    // -- Pull from a mailbox (IMAP/POP3) — ruling #11. English-only, except the consent
    // popup's reason, which is keyed x12 like every consent string; the anonymise +
    // kill-switch guarantees live in the (tested) backend.
    async function pullMailbox() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("mbox-result"), btn = $("mbox-btn");
      const host = ($("mbox-host").value || "").trim();
      const user = ($("mbox-user").value || "").trim();
      const password = $("mbox-pass").value || "";
      // Every line in #mbox-result is drawn through ooLive/ooLiveHtml from what this pull holds, so
      // it follows a language switch without a second request (row 367).
      if (!host || !user) { ooLive(out, () => t("Enter at least a host and user.")); return; }
      // A network action -> the ONE consent popup (invariant #14).
      if (typeof ensureOnline !== "function" || !await ensureOnline(t("Pull newsletters from your mailbox"))) return;
      const body = {
        protocol: $("mbox-proto").value, host, user, password,
        port: parseInt($("mbox-port").value || "0", 10) || 0,
        folder: ($("mbox-folder").value || "INBOX").trim(),
        limit: parseInt($("mbox-limit").value || "50", 10),
      };
      if (btn) btn.disabled = true;
      ooLive(out, () => t("Pulling from your mailbox…"));
      try {
        // The pull is a BACKGROUND JOB now (it is a network fetch plus a full
        // anonymise-and-store pass -- minutes of work that used to run inside the
        // request and freeze the app). The POST only STARTS it; the tally arrives
        // from the status endpoint, so read it from there and never off the start
        // response, whose result is still null.
        const d = await api("/api/newsletters/mailbox", { method: "POST", body: JSON.stringify(body) });
        $("mbox-pass").value = "";  // never keep the password in the field
        const st = await pollJobStatus("/api/newsletters/mailbox/status", {
          // The server's own progress words, as TEXT: esc() here showed an "&" as "&amp;".
          onProgress: (s) => { if (s && s.detail) { const detail = String(s.detail); ooLive(out, () => detail); } },
        });
        if (st && st.state === "error") {
          ooLiveHtml(out, () => `<span class="note err">${ooLabelHtml(esc(t("Pull failed")), esc(st.error || ""))}</span>`);
          return;
        }
        if (_jobStillRunning(st)) {
          // Stopped WATCHING, not finished. Reading st.result here would report the
          // not-yet-final tallies as zeros -- the honest answer is where to look.
          ooLive(out, () => t("Still pulling in the background — the task manager shows it."));
          return;
        }
        const res = (st && st.result) || {};
        const tl = res.tally || {}, n = (x) => fmtNum(x || 0, 0);
        ooLiveHtml(out, () => `<b>${n(tl.stored)}</b> ${esc(t("imported"))} · ${n(tl.duplicate)} ${esc(t("duplicates skipped"))}`
          + `<div class="muted" style="margin-top:5px">${esc(_nlAnonLine(tl))}</div>`
          + (res.disclosure ? `<div class="muted" style="margin-top:4px">${esc(res.disclosure)}</div>` : "")
          // R640: a Stop during the pull ended it; the tally is what came before it, never the mailbox's size.
          + (res.stopped_by_airplane_mode ? `<div class="note" style="margin-top:4px">${esc(t("Stopped by airplane mode: only the messages fetched before it were imported."))}</div>` : ""));
      } catch (e) {
        // 409 = airplane refusal (named as the kill switch), 422 = a network-free
        // validation refusal. Both still answer synchronously, before any socket.
        ooLiveHtml(out, () => `<span class="note err">${ooLabelHtml(esc(t("Pull failed")), esc(e.message))}</span>`);
      } finally { if (btn) btn.disabled = false; }
    }

    // ---- Settings → Storage (Q1006 / Q1010 / Q1011, ruled 2026-09-15; S04-08 S4) ---- //
    // Each lane's size, its budget, how fast it has grown, the disk left, and this
    // machine's boot reading beside the reference machine the budgets are sized for.
    // One loopback read (GET /api/storage/lanes); nothing here touches the network, so
    // nothing here passes ensureOnline. A raised budget is written through the SAME
    // PUT /api/scheduler/config the Wikipedia wizard uses -- one write path per setting.
    //
    // THE REFUSALS ARE THE POINT, and tests/lane_storage_node_test.js runs each one,
    // because none of them is visible in a diff:
    //   * an UNMEASURED growth draws words and no figure -- a rate with a number on it
    //     where nothing was measured is exactly what Q1006's "honest arithmetic" rules out;
    //   * a lane with NO PUBLISHED BUDGET says so -- never a 0, never an invented number;
    //   * an ABSENT lane reads "not created yet" or "not built yet", never 0 B -- a file
    //     that exists and is empty is a different, reportable fact;
    //   * an unreadable figure in the boot reading is named, never rounded into a number.
    function _storageLaneName(kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The consent popup's own lane labels where one exists (net-hosts.js): one name
      // per lane across the app, already x12.
      if (kind === "press") return t("Corpus");
      if (kind === "wiki") return t("Wikipedia / Wikimedia");
      if (kind === "law") return t("Law");
      if (kind === "osm") return t("Maps / OpenStreetMap");
      if (kind === "medical") return t("Medical papers (PubMed)");
      return String(kind);
    }
    function _storageLaneHover(kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (kind === "press") return t("Your main database file: press articles, imported newsletters and documents, statistics, markets, laws, and the individual Wikipedia pages you track.");
      if (kind === "wiki") return t("The Wikipedia lane’s own database file, beside your corpus. When your corpus is encrypted, this file is too, with the same passphrase.");
      return t("This lane’s own database file, beside your corpus. When your corpus is encrypted, this file is too, with the same passphrase.");
    }
    function _storageSignedBytes(n) {
      // A U+2212 minus, and the sign always shown: "+1.2 GB" and "−300 MB" are the two
      // facts a growth column states, and a bare "1.2 GB" would not say which. The sign
      // goes INSIDE the size's isolate, with the digits: outside it, an Arabic line put
      // the sign on the far side of the unit.
      return _sizeText(Math.abs(n), (i) => (i ? 1 : 0), n > 0 ? "+" : n < 0 ? "−" : "");
    }
    function _storagePct(share) {
      const pct = share * 100;
      // Never "0%" for a lane that holds something: that reads as empty.
      if (pct > 0 && pct < 1) return "<1";
      return String(Math.round(pct));
    }
    function _storageGrowthHtml(g) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      if (!g) return "";
      // `=== true` and a real delta, never truthiness: a payload that forgot the flag
      // must fall through to the words, not to a figure.
      if (g.measured === true && typeof g.delta_bytes === "number" && typeof g.span_days === "number") {
        const days = Math.max(1, Math.round(g.span_days));
        // The dates go through _ltrIsolate (app-library.js) and the signed figures carry
        // their own isolate (_sizeText): in the Arabic page "+6.0 MB" otherwise renders
        // as "MB 6.0+" and an ISO date with its year at the wrong end -- a misread, not
        // only an ugly one.
        const how = tf("Measured from {n} readings of this lane’s own size, {from} to {to}. A rate, not a forecast.",
          { n: g.samples, from: _ltrIsolate(String(g.from || "").slice(0, 10)), to: _ltrIsolate(String(g.to || "").slice(0, 10)) });
        if (g.delta_bytes === 0) {
          return `<span title="${esc(how)}">${esc(tf("No change in {days} days", { days }))}</span>`;
        }
        const head = tf("{delta} in {days} days", { delta: _storageSignedBytes(g.delta_bytes), days });
        const rate = typeof g.per_30_days_bytes === "number"
          ? `<div class="muted">${esc(tf("≈ {rate} per 30 days at that rate", { rate: _storageSignedBytes(g.per_30_days_bytes) }))}</div>`
          : "";
        return `<span title="${esc(how)}">${esc(head)}</span>${rate}`;
      }
      // The size cell already says why an absent lane has nothing to measure.
      if (g.reason === "absent" || g.reason === "unmeasurable") return "";
      if (g.reason === "unreadable") {
        return `<span class="muted" title="${esc(t("The size history could not be read from your corpus."))}">${esc(t("Could not be read"))}</span>`;
      }
      // no_history and too_short: WORDS ONLY on the surface. The numbers that explain
      // the wait (how many days so far, how many a rate needs) ride the hover, where
      // they cannot be mistaken for a measurement of growth.
      const why = g.reason === "too_short"
        ? tf("A rate needs {min} days of this lane’s size readings; there are {days} so far.",
          { min: g.min_span_days || 7, days: typeof g.span_days === "number" ? g.span_days : 0 })
        : t("No size readings yet. Each lane’s size is recorded at most hourly while collection runs.");
      return `<span class="muted" title="${esc(why)}">${esc(t("Not measured yet"))}</span>`;
    }
    function _storageBudgetHtml(lane) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const b = lane && lane.budget;
      if (!b) return "";
      if (b.gb == null) {
        const why = b.reason === "not_ruled"
          ? t("No budget has been decided for this lane, so none is shown. The app never invents one.")
          : t("The published budget table could not be read.");
        return `<span class="muted" title="${esc(why)}">${esc(t("No published budget"))}</span>`;
      }
      const src = b.source === "yours"
        ? tf("yours; the published default is {gb} GB", { gb: b.published_gb })
        : t("the published default");
      let html = `<b>${esc(tf("{gb} GB", { gb: b.gb }))}</b> <span class="muted">${esc(src)}</span>`;
      if (typeof b.used_share === "number") {
        html += `<div class="muted">${ooLtrPct(esc(tf("{pct}% used", { pct: _storagePct(b.used_share) })))}</div>`;
      }
      if (b.exhausted === true) {
        html += `<div class="card-caveat">${esc(lane.kind === "wiki"
          ? t("Budget reached: new page text is not stored until you raise it.")
          : t("Budget reached."))}</div>`;
      }
      if (b.setting && typeof b.min_gb === "number" && typeof b.max_gb === "number") {
        const k = esc(lane.kind);
        html += `<div class="row" style="gap:6px;align-items:center;margin-top:4px;flex-wrap:wrap">`
          + `<input type="number" id="storage-budget-${k}" min="${b.min_gb}" max="${b.max_gb}" step="1" value="${esc(b.gb)}" style="width:6em" aria-label="${esc(t("Budget in GB"))}">`
          // esc(JSON.stringify(...)), never a hand-written '...' around esc(): '&#39;'
          // decodes back to a quote BEFORE the handler runs (onclick_xss_esc_node_test.js).
          + `<button class="secondary" data-on-click="saveLaneBudget(${esc(JSON.stringify(String(lane.kind)))}, ${esc(JSON.stringify(String(b.setting)))}, this)">${esc(t("Save budget"))}</button>`
          + `<span id="storage-budget-msg-${k}" class="hint" role="status" aria-live="polite"></span></div>`;
      }
      return html;
    }
    function _storageSizeHtml(lane) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      let html;
      if (lane.size_state === "present" && typeof lane.bytes === "number") {
        html = `<b>${esc(humanBytes(lane.bytes))}</b>`;
      } else if (lane.size_state === "unmeasurable") {
        html = `<span class="muted" title="${esc(t("Your corpus is not a database file this app can measure (DATABASE_URL points elsewhere)."))}">${esc(t("Cannot be measured"))}</span>`;
      } else if (lane.implemented === false) {
        html = `<span class="muted" title="${esc(t("This lane arrives in a later release. It has no file yet."))}">${esc(t("Not built yet"))}</span>`;
      } else {
        html = `<span class="muted" title="${esc(t("This lane has no database file yet: it has never run."))}">${esc(t("Not created yet"))}</span>`;
      }
      if (typeof lane.other_volume_free_bytes === "number") {
        html += `<div class="muted">${esc(tf("On another drive: {free} free", { free: humanBytes(lane.other_volume_free_bytes) }))}</div>`;
      }
      return html;
    }
    function _storageTableHtml(rep) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const lanes = (rep && rep.lanes) || [];
      if (!lanes.length) return "";
      const rows = lanes.map((l) =>
        `<tr><td title="${esc(_storageLaneHover(l.kind))}">${esc(_storageLaneName(l.kind))}</td>`
        + `<td>${_storageSizeHtml(l)}</td><td>${_storageBudgetHtml(l)}</td>`
        + `<td>${_storageGrowthHtml(l.growth)}</td></tr>`).join("");
      return `<table><thead><tr><th>${esc(t("Lane"))}</th><th>${esc(t("On disk"))}</th>`
        + `<th>${esc(t("Budget"))}</th><th>${esc(t("Growth, last 30 days"))}</th></tr></thead>`
        + `<tbody>${rows}</tbody></table>`;
    }
    function _storageReadingHtml(rep) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const r = rep && rep.reading;
      if (!r) return "";
      const bits = [
        typeof r.cores === "number" ? tf("{n} CPU cores", { n: r.cores }) : t("CPU cores could not be read"),
        typeof r.ram_bytes === "number" ? tf("{size} of RAM", { size: humanBytes(r.ram_bytes) }) : t("RAM could not be read"),
        typeof r.disk_free_bytes === "number"
          ? tf("{size} of free disk", { size: humanBytes(r.disk_free_bytes) }) : t("free disk could not be read"),
      ];
      // The lead carries no colon of its own: the separator is the reader's (ooLabelHtml),
      // since a welded ": " drew "本机（启动时读取）： 4 个…" -- a Latin space after a
      // full-width colon (2026-09-27 re-walk O-5).
      const lead = r.when === "boot" ? t("This machine, read at boot") : t("This machine, read just now");
      const how = t("Read on this machine with no network: logical CPU cores, total RAM, and the free space on the drive that holds your data folder.");
      let html = `<div title="${esc(how)}">${ooLabelHtml(esc(lead), esc(bits.join(" · ")))}</div>`;
      // The reading beside the reference, and NO verdict between them: the reference's
      // "3.5 GB" is what its machine class reports, so a strict "below" would call the
      // reference machine smaller than itself (see src/config/hardware_reading.py).
      const ref = rep.table && rep.table.reference_machine;
      if (ref) {
        html += `<div>${esc(tf("The published budgets are sized for a reference machine with {cores} CPU cores and {ram} of RAM. Raise them if this machine has more room.",
          { cores: ref.cores, ram: humanBytes(ref.ram_bytes) }))}</div>`;
      } else if (rep.table_error) {
        html += `<div class="card-caveat" title="${esc(rep.table_error)}">${esc(t("The published budget table could not be read, so no budgets are shown."))}</div>`;
      }
      return html;
    }
    function _storageDiskHtml(rep) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const d = rep && rep.disk;
      if (!d) return "";
      if (typeof d.free_bytes !== "number") {
        return esc(t("The free space on the drive that holds your data folder could not be read."));
      }
      let html = esc(typeof d.total_bytes === "number"
        ? tf("Disk left: {free} free of {total} on the drive that holds your data folder.",
          { free: humanBytes(d.free_bytes), total: humanBytes(d.total_bytes) })
        : tf("Disk left: {free} free on the drive that holds your data folder.", { free: humanBytes(d.free_bytes) }));
      if (typeof rep.claimable_bytes === "number") {
        // Today's sizes against today's budgets: no rate enters this line, so it is
        // arithmetic about the present and never a forecast of when anything fills.
        // The server's three-state `budgets_fit` decides the tone, and only a `false`
        // warns -- an unknown is not drawn as a fit, and not as a failure either.
        // The warning is ONE keyed sentence pair, so each locale joins its own two
        // sentences: welded with a Latin space, zh read "…可用。 这超过了…" (re-walk O-5).
        const room = humanBytes(rep.claimable_bytes), free = humanBytes(d.free_bytes);
        html += rep.budgets_fit === false
          ? `<div class="card-caveat">${esc(tf("Your budgets can still take {room}; the drive has {free} free. That is more than the drive has free.", { room, free }))}</div>`
          : `<div class="muted">${esc(tf("Your budgets can still take {room}; the drive has {free} free.", { room, free }))}</div>`;
      }
      return html;
    }
    // The last /api/storage/lanes payload, so a language switch redraws the panel in the
    // new locale without asking the server again. Every size in it is written by
    // _sizeText, whose unit is translated ("35.6 MB" / "35.6 Mo"), and every line is a
    // tf() frame welded to a measured number, so the DOM walker can repaint none of it:
    // the panel kept the old locale for as long as it stayed open (click-through B14, Z2).
    let _laneStorageLast = null;
    // True while the last read failed: the table host then holds the error (ooLiveHtml), so a
    // language switch redraws the reading and disk lines from the last good payload and never
    // draws that old table back over the error (row 367).
    let _laneStorageErr = false;
    function _paintLaneStorage(rep, withTable = true) {
      if ($("storage-reading")) $("storage-reading").innerHTML = _storageReadingHtml(rep);
      if (withTable && $("storage-lanes")) $("storage-lanes").innerHTML = _storageTableHtml(rep);
      if ($("storage-disk")) $("storage-disk").innerHTML = _storageDiskHtml(rep);
    }
    // Registered in app-boot.js's ONE `oo:langchange` listener. Never fetches, and does
    // nothing until the panel was first drawn. A budget the operator is typing survives
    // the redraw: a language switch is not a reason to lose input.
    function repaintLaneStorageFromCache() {
      _paintEarlierCopies();   // R1042: its words follow a language switch too
      _paintSampleChecks();    // row 1085: so do these
      if (!_laneStorageLast) return;
      const kept = {};
      document.querySelectorAll('#storage-lanes input[id^="storage-budget-"]').forEach((el) => {
        kept[el.id] = el.value;
      });
      _paintLaneStorage(_laneStorageLast, !_laneStorageErr);
      Object.keys(kept).forEach((id) => { const el = $(id); if (el) el.value = kept[id]; });
    }
    async function loadLaneStorage() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const rep = await api("/api/storage/lanes");
        _laneStorageLast = rep;
        _laneStorageErr = false;
        ooLive($("storage-lanes"), null);   // an error line held there gives the host back to the table
        _paintLaneStorage(rep);
        loadEarlierCopies();
        loadSampleChecks();
      } catch (e) {
        // The error is now the table's state: a language switch (repaintLaneStorageFromCache)
        // must not draw the last good table back over it (row 367), and it still redraws the
        // reading and disk lines, which keep showing the last good payload.
        _laneStorageErr = true;
        ooLiveHtml($("storage-lanes"), () => `<span class="note err">${ooLabelHtml(esc(t("Storage could not be read")), esc(e.message))}</span>`);
      }
    }
    // R1042 (row 1088): earlier copies of library parts, kept by a change of how a part is stored until the new part opened and
    // passed its checks. One the app can vouch for goes at the next start (told once here); any other is listed, and only the
    // person's Delete, after a confirm, overwrites and removes it.
    let _earlierCopies = null;
    function _paintEarlierCopies() {
      const host = $("earlier-copies");
      if (!host) return;
      const r = _earlierCopies;
      const t = _rbT();
      if (!r || (!(r.removed || []).length && !(r.listed || []).length)) { host.hidden = true; host.innerHTML = ""; return; }
      host.hidden = false;
      let html = `<h3 style="margin:0 0 4px">${esc(t("Earlier copies of library parts"))}</h3>`;
      for (const x of (r.removed || [])) {
        html += `<p class="note ok" style="margin:2px 0">${esc(_rbTf("At this start, the earlier copy of part {part} was overwritten and removed, because the part that replaced it opened and passed its checks. {size} returned.", {part: fmtNum(x.part, 0), size: _fmtBytes(x.bytes || 0)}))}</p>`;
      }
      if ((r.removed || []).length) html += `<button data-on-click="dismissEarlierCopies()">${esc(t("Dismiss"))}</button>`;
      if ((r.listed || []).length) {
        html += `<p class="card-caveat" style="margin:6px 0">${esc(t("When the app changes how a part of your library is stored, it keeps the earlier copy until the new one has opened and passed its checks. These copies are still here, and each may hold articles in readable form."))}</p><ul style="margin:4px 0;padding-left:18px">`;
        for (const c of r.listed) {
          html += `<li>${esc(_rbTf("Part {part}, {size}, from {date}", {part: fmtNum(c.part, 0), size: _fmtBytes(c.bytes || 0), date: ooIsoDate(c.modified || "")}))}`;
          if (!c.replacement_present) html += ` <span class="note err">${esc(t("The part that replaced it is missing: this copy may be the only one of these articles."))}</span>`;
          html += ` <button data-earlier-copy="${esc(c.name)}" data-earlier-part="${esc(String(c.part))}" data-earlier-alone="${esc(c.replacement_present ? "" : "1")}" data-on-click="deleteEarlierCopy(this)">${esc(t("Delete"))}</button></li>`;
        }
        html += "</ul>";
      }
      host.innerHTML = html;
    }
    async function loadEarlierCopies() {
      try { _earlierCopies = await api("/api/database/earlier-copies"); } catch (e) { _earlierCopies = null; }
      _paintEarlierCopies();
    }
    async function deleteEarlierCopy(btn) {
      const name = btn.dataset.earlierCopy, part = btn.dataset.earlierPart;
      const ask = btn.dataset.earlierAlone
        ? _rbTf("Delete this earlier copy of part {part}? The part that replaced it is missing, so this may be the only copy of these articles. It is overwritten with zeros and removed, and cannot be brought back except from a backup.", {part})
        : _rbTf("Delete this earlier copy of part {part}? It is overwritten with zeros and removed, and cannot be brought back except from a backup.", {part});
      if (!window.confirm(ask)) return;
      btn.disabled = true;
      try {
        const r = await api("/api/database/earlier-copies/delete", {method: "POST", body: JSON.stringify({name, confirm: true, alone_acknowledged: !!btn.dataset.earlierAlone})});
        toast(_rbTf("Overwritten and removed. {size} returned.", {size: _fmtBytes(r.bytes || 0)}), "ok");
      } catch (e) {
        toast(ooLabelText(_rbT()("Could not delete the copy"), e.message), "err");
      }
      loadEarlierCopies();
    }
    async function dismissEarlierCopies() {
      try { await api("/api/database/earlier-copies/dismiss", {method: "POST"}); } catch (e) { /* shown again next time */ }
      loadEarlierCopies();
    }
    // Row 1085 (R1041, R1055): articles whose analysis an import kept from another version because a sample matched. Counts only; the
    // person starts and stops the background confirmation, which analyses each again, replaces what differs and removes its mark.
    let _sampleChecks = null;
    let _sampleChecksTimer = null;
    function _paintSampleChecks() {
      const host = $("sample-checks");
      if (!host) return;
      const r = _sampleChecks;
      const t = _rbT();
      const n = r && r.marked ? Number(r.marked.articles) || 0 : 0;
      const running = r && (r.state === "running" || r.state === "stopping");
      if (_sampleChecksTimer) { clearTimeout(_sampleChecksTimer); _sampleChecksTimer = null; }
      if (running && host.isConnected && host.offsetParent !== null) _sampleChecksTimer = setTimeout(loadSampleChecks, 4000);  // live tallies while it runs
      if (!r || (!n && !running && !r.error && !(r.replaced || r.confirmed_same || r.failed || r.absent))) { host.hidden = true; host.innerHTML = ""; return; }
      host.hidden = false;
      let html = `<h3 style="margin:0 0 4px">${esc(t("Analysis checked by sample"))}</h3>`;
      html += `<p style="margin:2px 0">${esc(_rbTf("{n} articles carry analysis kept from another version because a sample of their language matched.", {n: fmtNum(n, 0)}))}</p>`;
      html += `<p class="card-caveat" style="margin:4px 0">${esc(t("A sample cannot prove every article matches: with 300 matching articles per language, the share that differs is likely below 1% (95% confidence)."))}</p>`;
      if (r.confirmed_same || r.replaced || r.failed) {
        html += `<p class="note" style="margin:2px 0">${esc(_rbTf("Confirmed: {same} the same, {replaced} with rows replaced, {failed} could not be confirmed.", {same: fmtNum(r.confirmed_same || 0, 0), replaced: fmtNum(r.replaced || 0, 0), failed: fmtNum(r.failed || 0, 0)}))}</p>`;
      }
      if (r.absent) html += `<p class="note" style="margin:2px 0">${esc(_rbTf("{n} marked articles were deleted before they were confirmed.", {n: fmtNum(r.absent, 0)}))}</p>`;
      if (r.state === "running") html += `<p class="note" style="margin:2px 0">${esc(t("Confirming in the background."))}</p>`;
      else if (r.state === "stopping") html += `<p class="note" style="margin:2px 0">${esc(t("Stopping after the articles in progress."))}</p>`;
      else if (r.state === "stopped") html += `<p class="note" style="margin:2px 0">${esc(t("Stopped. The articles not yet confirmed keep their mark."))}</p>`;
      if (r.state === "error" || r.error) html += `<p class="card-caveat" style="margin:2px 0">${esc(_rbTf("The confirmation stopped on an error: {error}", {error: String(r.error || "")}))}</p>`;
      if (r.state === "running") {
        html += `<button data-on-click="sampleConfirmStop(this)">${esc(t("Stop"))}</button>`;
      } else if (n) {
        html += `<button title="${esc(t("Analyses each marked article again with this version, replaces any row that differs and removes its mark. Runs in the background; you can stop it; a stop keeps the marks of the articles not yet confirmed, and a restart resumes it."))}" data-on-click="sampleConfirmStart(this)">${esc(t("Confirm them"))}</button>`;
      }
      host.innerHTML = html;
    }
    async function loadSampleChecks() {
      try { _sampleChecks = await api("/api/database/sample-checks"); } catch (e) { _sampleChecks = null; }
      _paintSampleChecks();
    }
    async function sampleConfirmStart(btn) {
      if (btn) btn.disabled = true;
      try { _sampleChecks = await api("/api/database/sample-checks/confirm", {method: "POST"}); } catch (e) { toast(ooLabelText(_rbT()("Could not start"), e.message), "err"); }
      _paintSampleChecks();
    }
    async function sampleConfirmStop(btn) {
      if (btn) btn.disabled = true;
      try { _sampleChecks = await api("/api/database/sample-checks/stop", {method: "POST"}); } catch (e) { toast(ooLabelText(_rbT()("Could not stop"), e.message), "err"); }
      _paintSampleChecks();
    }
    async function saveLaneBudget(kind, setting, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const input = $("storage-budget-" + kind), msg = $("storage-budget-msg-" + kind);
      if (!input || !setting) return;
      const gb = Number(input.value), min = Number(input.min), max = Number(input.max);
      if (!Number.isInteger(gb) || gb < min || gb > max) {
        // Refused, never rounded or clamped: the server refuses both too (in English, as
        // a field name), and saying so here, in the operator's language, keeps their
        // number on screen while they fix it. The bounds are the server's, drawn on the input.
        // Drawn through ooLive (row 367). The line sits inside #storage-lanes, so a redraw of the
        // table takes it away: it is a transient message, and a gone node is simply dropped.
        ooLive(msg, () => tf("Enter a whole number of GB from {min} to {max}.", { min: input.min, max: input.max }));
        return;
      }
      if (btn) btn.disabled = true;
      try {
        await api("/api/scheduler/config", { method: "PUT", body: JSON.stringify({ [setting]: gb }) });
        // Re-read, so the row shows what the SERVER now holds (a refused value never
        // lingers on screen as if it had been taken), then confirm on the fresh row.
        await loadLaneStorage();
        ooLive($("storage-budget-msg-" + kind), () => t("Saved."));
      } catch (e) {
        ooLive(msg, () => ooLabelText(t("Not saved"), e.message));
      } finally { if (btn) btn.disabled = false; }
    }

    // ---- Backup v2: one signed archive; restore = MERGE with a preview ---- //
    let _v2Token = null;
    // Local LLM models — an OPT-IN companion backup (models live outside the corpus,
    // so they are a SEPARATE artifact; restore is additive + bit-identical). PR 6.
    // -- Large data backup: stream wiki dumps + maps + models to a folder/drive --- //
    // Server-side copy (never the browser). The corpus stays in the encrypted full
    // backup; these public re-downloadable blobs are copied as-is. Pausable job.
    let _fbPoll = null;
    function _fbCats() {
      const c = [];
      if ($("fb-wiki") && $("fb-wiki").checked) c.push("wiki_dumps");
      if ($("fb-osm") && $("fb-osm").checked) c.push("osm_regions");
      if ($("fb-models") && $("fb-models").checked) { c.push("models"); c.push("hf_models"); }
      return c;
    }
    // ---- Unified Export/Backup dialog -------------------------------------- //
    // ONE entry: pick a folder, choose what to include (inventory-driven), and it
    // drives the ALWAYS-WORKS streaming engines — the encrypted corpus (volumes +
    // parity) then the large public blobs (folder stream) — into that one folder.
    // No new backend: reuses /backup/v2/volumes + /backup/folder. English-only.

    // ---- Updates (Settings -> Advanced): check for a newer version, then install it ---------------------------------- //
    // The CHECK is the one in-process fetch (api.github.com, guarded session) so it asks the ONE consent popup first; the INSTALL is a click of its
    // own that stops the app, lets a helper process fast-forward the git checkout, and starts the app again. Never automatic, never silent.
    let _updCheck = null;
    function _updT() { return (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s); }
    function _updReason(reason) {
      const t = _updT();
      if (reason === "not_a_git_checkout") return t("This install is not a git checkout.");
      if (reason === "origin_not_this_repository") return t("This checkout's origin is not the project's repository.");
      if (reason === "not_on_main") return t("This checkout is not on the main branch.");
      if (reason === "local_changes") return t("This checkout has local changes.");
      if (reason === "git_unavailable") return t("git is not available on this computer.");
      return "";
    }
    function _updPaintInstall(install) {
      const box = $("upd-manual");
      if (!box) return;
      const t = _updT();
      if (!install || install.can_apply) { box.hidden = true; box.replaceChildren(); return; }
      box.hidden = false;
      // The sentence is held through ooLive, so it follows a language switch (row 367); the steps are commands, never translated.
      const p = document.createElement("p"), reason = install.reason;
      ooLive(p, () => t("This install cannot be updated from here.") + " " + _updReason(reason) + " " + t("To update it yourself:"));
      const pre = document.createElement("pre");
      pre.textContent = (install.manual_steps || []).join("\n");
      box.replaceChildren(p, pre);
    }
    // The sentence for the last update's outcome, from the status answer's last_result (a render: it never fetches).
    function _updLastSay(r) {
      const t = _updT();
      if (r && (r.status === "updated" || r.status === "already_current")) return t("The last update was installed.");
      if (r && (r.status === "started" || r.status === "helper_failed")) return t("The last update did not finish. If the app misbehaves, re-run the installer.");
      if (r && r.status === "start_failed_rolled_back_schema") return t("The new version did not start, so the update was undone and the previous version started again. That version also changes the database, and may already have done so before failing: if the app misbehaves, restore your last backup or re-run the installer on the new version.");
      if (r && r.status === "start_failed_rolled_back") return t("The new version did not start, so the update was undone and the previous version started again.");
      if (r && r.status === "dependencies_changed") return t("The new version changes the app's dependencies, so it was not installed here and nothing was changed. Update by running the installer again (git pull, then install.sh or install.ps1).");
      if (r && r.status === "app_started_during_update") return t("The app was started again while the update was being installed. Close it and start it once more so it runs the whole new version.");
      if (r && r.status === "start_unconfirmed") return t("The last update was installed, but the app took a long time to start. If it misbehaves, re-run the installer.");
      if (r && r.status === "rollback_incomplete") return t("The last update failed and could not fully restore the previous version. Re-run the installer.");
      if (r) return t("The last update was not applied; the previous version was kept.");
      return "";
    }
    async function updLoadStatus() {
      const cur = $("upd-current"), last = $("upd-last");
      try {
        const st = await api("/api/system/update/status", { polled: true });
        if (cur) cur.textContent = st.current || "";
        _updPaintInstall(st.install);
        // Held through ooLive from this answer, so it follows a language switch with no request (row 367).
        const r = st.last_result;
        ooLive(last, () => _updLastSay(r));
      } catch (e) { /* the check below reports its own failure */ }
    }
    async function updCheck() {
      const t = _updT();
      const msg = $("upd-msg"), go = $("upd-apply");
      if (go) go.hidden = true;
      // #upd-msg is drawn through ooLive from what this check holds (it and updApply take it in turn), so each line
      // follows a language switch with no second check (row 367).
      ooLive(msg, () => "");
      if (!await ensureOnline(t("Check GitHub for a newer version of the app, and for that release's date when the version numbers are the same"))) return;
      ooLive(msg, () => t("Checking…"));
      try {
        _updCheck = await api("/api/system/update/check", { method: "POST" });
      } catch (e) {
        _updCheck = null;
        const code = e && e.detail && e.detail.code;
        ooLive(msg, () => code === "airplane" ? t("Airplane mode is on: the update check did not run.")
          : code === "protected_no_proxy" ? t("Protected mode has no usable proxy: the update check did not run.")
          : code === "settings_unreadable" ? t("The settings could not be read, so the update check did not run: network actions are refused as if protected mode were on. Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in Settings and save. Then try again.")
          : t("The update check failed."));
        return;
      }
      const version = _updCheck.latest || "";   // a version, never translated: held so no raw write sits beside t() here
      ooLive($("upd-latest"), () => version);
      _updPaintInstall(_updCheck.install);
      // Tags only (R760): with no published release there is nothing to update to, said as such and never "up to date" or anything offered instead.
      if (_updCheck.no_release) { ooLive(msg, () => t("No release has been published yet, so there is nothing to update to.")); return; }
      // Row 1384: the release's own number is not the release: an install made before the tag says so, and one nothing can place says that.
      if (_updCheck.same_version === "unknown") { ooLive(msg, () => t("This install has the same version number as the newest release, but the app could not check whether it is exactly that release. To get the newest code, run the installer again (git pull, then install.sh or install.ps1).")); return; }
      if (!_updCheck.update_available) { ooLive(msg, () => t("You are up to date.")); return; }
      if (_updCheck.same_version === "older") ooLive(msg, () => t("This install was made before the newest release was published. It has the same version number, but it lacks the release's last changes. You can update to the release."));
      else ooLive(msg, () => t("A newer version is available."));
      if (go) go.hidden = !(_updCheck.install && _updCheck.install.can_apply);
    }
    async function updApply() {
      const t = _updT();
      const msg = $("upd-msg");
      if (!_updCheck || !_updCheck.update_available) return;
      // Renders, not strings: #upd-msg holds them through ooLive, so each is said again in the new language on a switch (row 367).
      const protectedSay = () => t("Protected mode is on, so the update did not start: it would connect to GitHub directly, not through your proxy. Switch to standard mode to update, or update by hand through your proxy.");
      // R766: settings that could not be read are refused as protected, but said as what they are.
      const unreadableSay = () => t("The settings could not be read, so the update did not start: network actions are refused as if protected mode were on. Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in Settings and save. Then try again.");
      // Protected mode is refused by the server anyway: say so BEFORE the consent popup, which would otherwise take the app online for nothing.
      try {
        const st = await api("/api/system/update/status", { polled: true });
        // #upd-msg is drawn through ooLive (row 367): each line is said again in the new language on a switch.
        if (st && st.blocked === "protected") { ooLive(msg, protectedSay); return; }
        if (st && st.blocked === "settings_unreadable") { ooLive(msg, unreadableSay); return; }
      } catch (_e) { /* the server's own refusal below still names it */ }
      // The helper downloads after this app has stopped, where no socket guard reaches: so the ONE consent popup comes first (invariant #14),
      // and the server refuses the apply anyway while airplane mode is on.
      if (!await ensureOnline(t("Download the app update from GitHub"))) return;
      if (!window.confirm(t("Update now? The app stops, the new version is downloaded with git from github.com, and the app starts again by itself. Your data folder is not touched. Nothing is installed without this click, and no package is downloaded: a version that changes the app's dependencies is left to the installer. The download uses a direct connection, which is why updating is refused in protected mode."))) return;
      const go = $("upd-apply"), chk = $("upd-check");
      if (go) go.disabled = true;
      if (chk) chk.disabled = true;
      try {
        await api("/api/system/update/apply", { method: "POST", body: JSON.stringify({ confirm: true, ref: _updCheck.ref, sha: _updCheck.sha }) });
        ooLive(msg, () => t("The app is stopping to update and will start again by itself. Reload this page in a minute."));
        if (go) go.hidden = true;
      } catch (e) {
        const code = e && e.detail && e.detail.code;
        // the server's own reason, a fixed sentence, shown as text after the translated one
        const detail = (e && typeof e.detail === "string" && e.detail) ? e.detail : "";
        let say = () => t("The update could not start; nothing was changed.") + (detail ? " (" + detail + ")" : "");
        if (code === "protected") say = protectedSay;
        else if (code === "settings_unreadable") say = unreadableSay;
        else if (code === "airplane") say = () => t("Airplane mode is on, so the update did not start. Go online first.");
        ooLive(msg, say);
        if (go) go.disabled = false;
        if (chk) chk.disabled = false;
      }
    }
    (function _updWire() {
      const sec = document.querySelector('details[data-adv="update"]');
      if (sec) sec.addEventListener("toggle", () => { if (sec.open) updLoadStatus(); });
    })();
