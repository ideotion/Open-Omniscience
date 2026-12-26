/* app-core.js — core runtime and chrome services

   Core helpers ($, esc, safeUrl), the frontend error-capture feed, the activity
   indicator and toasts, the language menu, the first-launch guided setup, airplane
   mode with its network-consent popup and the AI egress window, adaptive polling,
   vitals, the task manager and its job controls, and the api client with its retry,
   health and crash-screen layer.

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
    const $ = (id) => document.getElementById(id);
    // Escapes ' too: data reaches single-quoted attributes (data-on-click='…'), where
    // an apostrophe in scraped content would otherwise break out (audit 0.0.9).
    const esc = (s) => (s == null ? "" : String(s).replace(/[&<>"']/g,
      c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c])));
    // An ISO date (or "YYYY-MM-DD HH:MM") put into a sentence or a "name · date" line. Under a
    // right-to-left document an Arabic letter before it makes the digits Arabic numbers (rule W2)
    // and the hyphen stops joining them, so 2025-12-14 draws as 14-12-2025; wrapped in a
    // first-strong isolate (U+2068..2069) it stays one run in its own order. Left-to-right text is
    // byte-identical. A date ALONE in its own cell needs none. 0.5.1 item 46 (#1498 was the keyed frames).
    function ooIsoDate(s, n) {
      const v = String(s == null ? "" : s).slice(0, n || 10);
      return (v && document.documentElement.dir === "rtl") ? "\u2068" + v + "\u2069" : v;
    }
    function ooIsoDateTime(s) {
      const v = String(s == null ? "" : s).slice(0, 16).replace("T", " ");
      return (v && document.documentElement.dir === "rtl") ? "\u2068" + v + "\u2069" : v;
    }
    // Row 534 (R877): while the re-index window is open, a keyword view says so before its figures arrive.
    // `rb` is the endpoints' `rebuilding` field: {done, total} from the drain, {} while the heal rebuilds, {waiting} when
    // nothing rebuilds (row 567), absent when the window is closed.
    // Text only (the progress line only when the counts are known): never a zero, never a figure from another time.
    function ooWindowNoteText(rb) {
      if (!rb || typeof rb !== "object") return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (s, v) => (window.OOI18N && OOI18N.tf) ? OOI18N.tf(s, v)
        : String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
      const num = (x) => (typeof fmtNum === "function") ? fmtNum(x, 0) : String(x);
      // Row 567 (R886): the window is open and nothing rebuilds: say why it waits, never that a rebuild runs.
      if (typeof rb.waiting === "string" && rb.waiting) {
        const w = rb.waiting;
        if (w === "import") return t("Keyword figures are not rebuilt yet: they wait for the running import to finish. This view may take longer until then.");
        if (w === "guard") return t("Keyword figures are not rebuilt yet: writing to the database is paused because its storage needs attention. This view may take longer until then.");
        if (w === "memory" || w === "disk" || w === "memory_and_disk") return t("Keyword figures are not rebuilt yet: there is not enough free memory or disk space to rebuild them. This view may take longer until then.");
        if (w === "failed") return t("Keyword figures are not rebuilt yet: the last rebuild did not finish; the app tries again within a few minutes. This view may take longer until then.");
        return t("Keyword figures are not rebuilt yet: the app starts rebuilding them within a few minutes. This view may take longer until then.");
      }
      let s = t("Keyword figures are being rebuilt after an import; this view may take longer until that finishes.");
      if (typeof rb.total === "number" && rb.total > 0 && typeof rb.done === "number") {
        s += " " + tf("{done} of {total} imported articles analysed.", {done: num(rb.done), total: num(rb.total)});
      }
      return s;
    }
    // Draws the note into `host` as a text node (never markup), or clears it when there is no note.
    function ooWindowNotePaint(host, rb) {
      if (!host) return;
      const s = ooWindowNoteText(rb);
      host.textContent = "";
      if (!s) return;
      const d = document.createElement("div");
      d.className = "note oo-window-note";
      d.setAttribute("role", "status");
      d.setAttribute("data-i18n-dyn", "");
      d.textContent = s;
      host.appendChild(d);
    }
    // Asks the one cheap read (a primary-key lookup of the marker) and draws the note into `host`. Resolves to the
    // `rebuilding` value (null when the window is closed or the read failed: then nothing is drawn).
    async function ooWindowNoteInto(host) {
      let rb = null;
      try {
        const r = await fetch("/api/insights/window-note", { headers: { Accept: "application/json" } });
        if (r.ok) rb = (await r.json()).rebuilding || null;
      } catch (_e) { rb = null; }
      ooWindowNotePaint(host, rb);
      return rb;
    }
    // Row 546 (R879): while the window is open a keyword view reads for at most 5 s. A read that did not finish comes
    // back as a 503 whose detail says `not_read`; api() turns it into an error marked `notRead` (with `rebuilding`).
    // The view then shows the note, "These figures were not read yet." and ONE button that asks the same view once
    // with read_now=1: never partial figures, zeros, an earlier answer or a generic error, and nothing re-asks on its own.
    const OO_KW_VIEW_RE = /^\/api\/insights\/(top|trending|trending-windows|trend|associations|keyword-stats|context|graph)(\?|$)/;
    // Seen open: the last keyword answer carried the note (or was not read). A keyword read that answers without the note
    // clears it. While it is set, api() issues no POLLED keyword read and retries no keyword read (R879 (3)).
    let _ooKwWindowSeenOpen = false;
    function ooKwWindowSeenOpen() { return _ooKwWindowSeenOpen; }
    function _ooKwSeen(path, rb) { if (OO_KW_VIEW_RE.test(path)) _ooKwWindowSeenOpen = !!rb; }
    function ooNotReadText(rb) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return [ooWindowNoteText(rb || {}), t("These figures were not read yet.")].filter(Boolean).join(" ");
    }
    function ooNotReadError(rb, skipped) {
      const err = new Error(ooNotReadText(rb));
      err.notRead = true;
      err.skipped = !!skipped;  // true: api() sent no request (a polled read while the window is open)
      err.rebuilding = rb || {};
      err.status = 503;
      return err;
    }
    // The same path with read_now=1 (the button's one read); `now` false gives the path unchanged.
    function ooReadNowPath(path, now) {
      if (now === false) return path;
      return path + (path.indexOf("?") === -1 ? "?" : "&") + "read_now=1";
    }
    // Draws the not-read block into `host` (text nodes only): the note, the line and the button. `readNow` is called
    // ONCE per click and must return a promise; the button stays disabled until it settles, so a second click while
    // the read runs starts nothing (the server also shares identical clicks as one read).
    function ooNotReadPaint(host, rb, readNow) {
      if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      host.textContent = "";
      const box = document.createElement("div");
      box.className = "note oo-not-read";
      box.setAttribute("role", "status");
      box.setAttribute("data-i18n-dyn", "");
      const line = document.createElement("div");
      line.textContent = ooNotReadText(rb);
      box.appendChild(line);
      if (typeof readNow === "function") {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "tiny secondary oo-read-now";
        b.textContent = t("Read them now (this slows the import's analysis while it runs)");
        b.addEventListener("click", () => {
          if (b.disabled) return;
          b.disabled = true;
          Promise.resolve().then(readNow).catch(() => {}).finally(() => { b.disabled = false; });
        });
        box.appendChild(b);
      }
      host.appendChild(box);
    }
    // The catch-side helper: true (and the block drawn into `host`) when `e` is a read the open window stopped.
    function ooKwNotRead(host, e, readNow) {
      if (!(e && e.notRead)) return false;
      ooNotReadPaint(host, e.rebuilding, readNow);
      return true;
    }
    // Row 496: a moment the SERVER wrote, as a Date. Many columns are a plain DateTime that SQLite gives back
    // with no zone although the app wrote datetime.now(UTC), and new Date() reads a zone-less date-time as the
    // reader's LOCAL time, so "N ago" and the shown clock were off by the reader's UTC offset. Only the exact
    // shape YYYY-MM-DDThh:mm[:ss[.fff]] with no zone is read as UTC; a date-only string, a Z or an offset, a
    // number and anything else go to new Date() unchanged. A third-party time (a provider's own string) must not
    // come here: its callers pass asGiven to fmtAgo / fmtRelative / fmtDateTime (the list is in the row 496 PR).
    function ooTimeIsZoneless(v) {
      return typeof v === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?$/.test(v);
    }
    function ooServerTime(v) {
      if (ooTimeIsZoneless(v)) return new Date(v + "Z");
      return new Date(v);
    }
    // Rows 472/473: the calendar day a moment falls on in the reader's LOCAL time, as YYYY-MM-DD.
    // toISOString() alone gives the UTC day, which west of UTC in the evening is already tomorrow
    // and east of UTC in the morning still yesterday. ms defaults to now. The one copy: the agenda's
    // "from today" and the synthesis note's date use it; the markets brush's dayOf (app-markets.js) is the same
    // arithmetic, kept inline because chart suites extract ooChart on its own, and a node test pins the two equal.
    function ooLocalDay(ms) {
      const d = new Date(ms === undefined ? Date.now() : ms);
      return new Date(d.getTime() - d.getTimezoneOffset() * 6e4).toISOString().slice(0, 10);
    }
    // Row 457 (R847): an article's date, as escaped HTML. Its own date (published_at) exactly as before;
    // for an article whose page gave none, the date its feed gave the item, always flagged as the feed's,
    // with why on hover; "" when neither is recorded, so a caller that says "undated" still does. Only a
    // payload the server gave feed_entry_published_at can show a feed date, so a surface nobody taught
    // never shows one bare.
    function ooArticleDateHtml(a, n) {
      if (!a) return "";
      if (a.published_at) return esc(ooIsoDate(a.published_at, n));
      if (!a.feed_entry_published_at) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const why = t("This page gave no date of its own. This is the date the source's feed gave the item, which can be when it was posted or last updated in the feed rather than when it was first published.");
      return `${esc(ooIsoDate(a.feed_entry_published_at, n))} <span class="muted feed-date" title="${esc(why)}">· ${esc(t("the feed's date"))}</span>`;
    }
    // Row 459 (R853): the line under an article chart saying how many of ITS articles have no date of their
    // own: drawn at the day the app collected them (kind "collection", the keyword-index charts) or left out
    // (kind "left_out" / "left_out_figure", the charts and figures read off the publication date alone), and
    // how many of those carry the feed's date. u is the server's undated block, counted over exactly what the
    // chart shows. Absent when n is 0; "not counted" when the server could not count, never 0 and never
    // silence. range = the bucket keys still drawn when the reader narrowed the chart to a time range (null
    // when it shows the whole series): the count is then summed from the block's by_bucket, or "not counted"
    // for that range when the block has none.
    function ooUndatedCounts(u, range) {
      if (!u || typeof u !== "object") return null;
      if (typeof u.n !== "number") return {n: null, m: null};
      if (!range) return {n: u.n, m: (typeof u.feed_dated === "number") ? u.feed_dated : null};
      if (!Array.isArray(u.by_bucket)) return {n: null, m: null};
      const keep = new Set(range);
      let n = 0, m = 0;
      for (const b of u.by_bucket) {
        if (keep.has(b.date)) { n += b.n; m += b.feed_dated; }
      }
      return {n: n, m: m};
    }
    function ooUndatedText(u, range) {
      const c = ooUndatedCounts(u, range);
      if (!c || c.n === 0) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (mm, k) => (v[k] == null ? mm : v[k])));
      if (c.n == null) return t("Articles without a date of their own: not counted");
      const num = (x) => (typeof fmtNum === "function") ? fmtNum(x, 0) : String(x);
      const v = {n: num(c.n), m: c.m == null ? "" : num(c.m)};
      const kind = u.kind;
      if (kind === "left_out") {
        return c.m == null ? tf("Articles without a date of their own: {n}, left out of this chart; feed dates not counted", {n: v.n})
          : tf("Articles without a date of their own: {n}, left out of this chart; with the feed's date: {m}", {n: v.n, m: v.m});
      }
      if (kind === "left_out_figure") {
        return c.m == null ? tf("Articles without a date of their own: {n}, left out of this figure; feed dates not counted", {n: v.n})
          : tf("Articles without a date of their own: {n}, left out of this figure; with the feed's date: {m}", {n: v.n, m: v.m});
      }
      return c.m == null ? tf("Articles without a date of their own: {n}, drawn at the day the app collected them; feed dates not counted", {n: v.n})
        : tf("Articles without a date of their own: {n}, drawn at the day the app collected them; with the feed's date: {m}", {n: v.n, m: v.m});
    }
    function ooUndatedMethod(u) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const kind = u && u.kind;
      if (kind === "left_out") return t("This chart dates each article by the date its page gives, so an article whose page gave none is not in it. This counts those articles under the same filters, and how many of them carry a date the source's feed gave the item.");
      if (kind === "left_out_figure") return t("This figure dates each article by the date its page gives, so an article whose page gave none is not in it. This counts those articles under the same filters, and how many of them carry a date the source's feed gave the item.");
      return t("The app dates each article by the date its page gives. An article whose page gave none is drawn at the day the app collected it, which is not the day it was published. This counts those articles among the ones this chart shows, and how many of them carry a date the source's feed gave the item.");
    }
    function ooUndatedLine(u, range) {
      const text = ooUndatedText(u, range);
      if (!text) return "";
      return `<div class="hint undated-line" title="${esc(ooUndatedMethod(u))}">${esc(text)}</div>`;
    }
    // R853 condition 4: the short mark on a trending card whose sparkline includes articles drawn at their
    // collection date, the full line one click away (a <details>, keyboard and touch included).
    function ooUndatedMark(u) {
      const text = ooUndatedText(u);
      if (!text) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (mm, k) => (v[k] == null ? mm : v[k])));
      const short = (typeof u.n === "number") ? tf("◷ {n} by collection date", {n: (typeof fmtNum === "function") ? fmtNum(u.n, 0) : String(u.n)})
        : t("◷ dates not counted");
      return `<details class="undated-mark"><summary title="${esc(ooUndatedMethod(u))}">${esc(short)}</summary>`
        + `<div class="hint undated-line">${esc(text)}</div></details>`;
    }
    // Row 286 (R775): the OpenStreetMap surfaces (the picker's lane cell, the map's OSM line, the
    // completeness heads, the object and place cards) state the date of the last daily change file
    // applied in order since the extract, BESIDE the extract's date and never in its place. dd is the
    // backend's ONE country_data_date (src/osm/lane_models.py): its data time, never the day it was
    // applied here; with no file applied the clause is empty and the surface keeps its extract date
    // alone; with files applied and their date not read it says so, and nothing stands in for it.
    // The words claim the files were applied, never that every object is current to that date.
    function ooOsmUpdated(dd) { return !!(dd && (dd.updates === "dated" || dd.updates === "date_not_read")); }
    function ooOsmUpdatesClause(dd) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      if (!ooOsmUpdated(dd)) return "";
      return (dd.updates === "dated" && dd.last_diff)
        ? tf("daily change files applied through {date}", { date: ooIsoDate(dd.last_diff) })
        : t("daily updates applied, data date not read");
    }
    // The clause as HTML, after a " · ", with its method on hover; "" when no file was applied.
    function ooOsmUpdatesHtml(dd) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const c = ooOsmUpdatesClause(dd);
      return c ? ` · <span title="${esc(t("The date of the last daily change file applied in order since the extract, as the file itself states it, not the day it was applied here. It says those changes were applied, not that every object is current to that date."))}">${esc(c)}</span>` : "";
    }
    // A compound number token that must keep its left-to-right order beside Arabic text: a
    // leading "+N" (the plus is drawn on the far side of the digits) or a "lo–hi" range (drawn
    // hi–lo). First-strong isolate, only under a right-to-left page; left-to-right output is the
    // input unchanged, and an empty value stays empty. The same shape as ooIsoDate.
    function ooLtrIsolate(s) {
      const v = String(s == null ? "" : s);
      return (v && document.documentElement.dir === "rtl") ? "\u2068" + v + "\u2069" : v;
    }
    // A percent figure keeps its sign on the far side of the digits beside Arabic text (ruled 2026-11-07, item 46
    // S4 b: the sign after the digits, a range low to high). For a SENTENCE that a translation frame has already
    // composed ("{pct}% used"), where the sign sits inside the translator's own string and cannot be handed in:
    // every "digits then percent" run in it gets the same first-strong isolate. Only under a right-to-left page;
    // left-to-right output is the input unchanged.
    function ooLtrPct(s) {
      const v = String(s == null ? "" : s);
      return (v && document.documentElement.dir === "rtl")
        ? v.replace(/[\d\u0660-\u0669][\d\u0660-\u0669.,\u066B\u066C]*\s?[%\u066A]/g, "\u2068$&\u2069") : v;
    }
    // Render an ingested URL as a link only if it is plain http(s) — esc() does NOT
    // neutralize a javascript:/data: scheme, which would execute on click (S-005).
    const safeUrl = (u) => {
      const cleaned = String(u == null ? "" : u).replace(/[\x00-\x20\x7f]+/g, "");
      if (/^https?:\/\//i.test(cleaned)) return cleaned;        // absolute http(s)
      if (/^[a-z][a-z0-9+.\-]*:/i.test(cleaned)) return "";      // any other scheme -> reject
      return cleaned;                                            // relative / same-origin
    };

    // "Label: value" with the READER's separator. French puts a space before the colon,
    // Chinese and Japanese write a full-width one, so the colon cannot be a hard-coded
    // ": " welded after a t() label -- that printed "seuil absolu: 0.5" and "Privé (local
    // ; …): 12 Go" in French (click-through B14, Z3). Both go through the ONE keyed frame
    // the import dialog's progress line already uses ("{prefix}: {text}", J9), so every
    // locale states its own separator once. `labelHtml` and `valueHtml` are HTML the
    // caller has already escaped; the frame is filled with markers and escaped first, so
    // nothing a translation holds is ever read as markup.
    function ooLabelHtml(labelHtml, valueHtml) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return esc(tf("{prefix}: {text}", {prefix: "\u0001", text: "\u0002"}))
        .replace("\u0001", () => labelHtml).replace("\u0002", () => valueHtml);
    }
    // The same for plain TEXT (a title, a toast, textContent): nothing escaped here.
    function ooLabelText(label, value) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return tf("{prefix}: {text}", {prefix: "\u0001", text: "\u0002"})
        .replace("\u0001", () => String(label)).replace("\u0002", () => String(value == null ? "" : value));
    }
    // A plain enumeration ("a, b, c") with the READER's list punctuation -- "、" in zh
    // and ja, "،" in ar -- through ONE keyed frame that appends each item, the list
    // counterpart of the label frame above (the 2026-09-27 re-walk, N-5: a hover read
    // "(2 مقالة, ارتباط 3.9)" with a Latin comma). Plain TEXT in, plain text out.
    function ooListJoin(items) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return (items || []).map(String).reduce((acc, x, i) =>
        (i === 0 ? x : tf("{list}, {item}", {list: "\u0001", item: "\u0002"})
          .replace("\u0001", () => acc).replace("\u0002", () => x)), "");
    }

    // A SENTENCE THE SERVER WROTE -- a caveat, a method, a reason -- in the reader's language (row 206). The server
    // sends `obj[field]` (English) and, through src/shared_text.py's said(), `obj[field + "_i18n"]`: keyed frames
    // [{t, v, tr?}] whose template is a locale key and whose values are data (a `tr` value is itself a keyed word;
    // a number is written with the shared formatter). Without frames, an English sentence that IS a key is looked up;
    // anything else is shown as sent -- and, on a page that is not English, behind the visible "Server text, in
    // English" label in its own left-to-right span (R289), never passed off as translated.
    // `ooSaidText` returns plain TEXT (a title, a textContent); `ooSaidHtml` returns escaped HTML.
    function _ooSaidFramed(obj, field) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      const lang = (window.OOI18N && OOI18N.current) ? OOI18N.current() : "en";
      const frames = obj && obj[field + "_i18n"];
      if (Array.isArray(frames)) {
        let unkeyed = false;
        // One frame, and every frame nested in a hole (a reason that quotes what each probe said): each part reads in
        // the page's language, and any part this locale does not hold marks the whole as English.
        const one = (f, depth) => {
          // A template this page's locale does not hold (a newer server, a cached older page) fills in ENGLISH:
          // tf gives no sign of it, so ask t() -- and label the result rather than pass it off as translated.
          if (t(f.t) === f.t) unkeyed = true;
          const v = {}, src = (f.v && typeof f.v === "object") ? f.v : {};
          const tr = Array.isArray(f.tr) ? f.tr : [];
          Object.keys(src).forEach(k => {
            const x = src[k];
            if (x == null) return;
            if (typeof x === "object" && typeof x.t === "string" && depth < 4) v[k] = one(x, depth + 1);
            else if (typeof x === "object") return;
            else if (tr.indexOf(k) !== -1) v[k] = t(String(x));
            else if (typeof x === "number" && typeof fmtNum === "function") v[k] = fmtNum(x);
            else v[k] = String(x);
          });
          return tf(f.t, v);
        };
        const out = frames.filter(f => f && typeof f.t === "string").map(f => one(f, 0)).filter(Boolean).join(" ");
        if (out) return {text: out, english: unkeyed && lang !== "en"};
      }
      const s = (obj && obj[field] != null) ? String(obj[field]) : "";
      if (!s) return {text: "", english: false};
      const tr = t(s);
      return {text: tr, english: tr === s && lang !== "en"};
    }
    function ooSaidText(obj, field) {
      const r = _ooSaidFramed(obj, field);
      if (!r.english) return r.text;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      return ooLabelText(t("Server text, in English"), r.text);
    }
    // Drawn in the page's language, like every t() line: a surface follows a language switch when it redraws. (A
    // keyed constant could go in as English for the i18n walker to re-translate on a switch, but the walker skips
    // every [data-i18n-dyn] container, where that English would then stand unlabelled.)
    // The notes a counted law diff carries (row 1278, src/law/track.py COUNTED_NOTES): fixed
    // sentences stored as '# ' lines. ooLawDiffNote gives a note's translated text, or null for
    // any other line (a '#' line that is not ours stays as stored). Both law diff views use it.
    const OO_LAW_DIFF_NOTES = new Set([
      "# Counted, not aligned (the changed part is too large to align quickly): a passage that only moved is not shown.",
      "# Removed and added lines alternate in groups of 100, each in its text's order.",
      "# More lines changed than are shown here.",
      "# No line was added or removed: the text was only reordered.",
    ]);
    function ooLawDiffNote(line) {
      if (!OO_LAW_DIFF_NOTES.has(line)) return null;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      return t(line.slice(2));
    }

    // Row 1276 (R1125): the PDF reader's refusals, in the active language. The server stores
    // "refused by a safety limit (<cause>)", "<n> of <m> pages unreadable" or "... ended
    // unexpectedly (code <c>)" (src/ingest/pdf.py's REASON_* sentences);
    // anything else returns null and stays the server's own words.
    function ooPdfReasonText(reason) {
      if (typeof reason !== "string") return null;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const causes = {
        "time": "Refused by a safety limit: time",
        "text size": "Refused by a safety limit: text size",
        "memory": "Refused by a safety limit: memory",
        "page count": "Refused by a safety limit: page count",
        "pdf structure": "Refused by a safety limit: PDF structure",
        "a reader limit on a page": "Refused by a safety limit: a reader limit on a page",
      };
      const limit = /^refused by a safety limit \((.+)\)$/.exec(reason);
      if (limit) return causes[limit[1]] ? t(causes[limit[1]]) : null;
      const pages = /^(\d+) of (\d+) pages unreadable$/.exec(reason);
      if (pages) return tf("{n} of {m} pages could not be read; not stored", {n: fmtNum(+pages[1], 0), m: fmtNum(+pages[2], 0)});
      const ended = /^pdf extraction failed: the reader process ended unexpectedly \(code (-?\d+|unknown)\)$/.exec(reason);
      if (ended) return tf("The PDF reader stopped unexpectedly (code {code}); not stored", {code: ended[1]});
      return null;
    }

    function ooSaidHtml(obj, field) {
      const r = _ooSaidFramed(obj, field);
      if (!r.english) return esc(r.text);
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s) => s;
      return ooLabelHtml(esc(t("Server text, in English")), `<span lang="en" dir="ltr">${esc(r.text)}</span>`);
    }

    // TEXT DRAWN IN THE ACTIVE LANGUAGE THAT FOLLOWS A LANGUAGE SWITCH (row 364, for the row 352 list). The i18n walker
    // records the first text it sees on a node as "the English", so a renderer that writes t() output into an ordinary
    // node leaves text no later switch can change. The walker keeps out of anything under [data-i18n-dyn].
    //   ooLive(el, render) keeps render and writes render() as TEXT, into one child <span data-i18n-dyn> it puts in el:
    //     el itself stays unmarked, so the walker goes on translating its own title, aria-label and placeholder (a
    //     button with a translated hover can take a live label).
    //   ooLiveHtml(el, render) writes render() as HTML into el and marks el itself (an HTML host may be a <tbody> or a
    //     <ul>, where a wrapping span would be wrong); the render must escape what it interpolates, and el's own hover
    //     attributes are left alone by the walker while it is held.
    //   ooLiveRepaint, called from the one oo:langchange listener in app-boot.js, calls each kept render again in the
    //     new language: it never fetches, so a render must draw from what it already holds.
    //   * Only the node passed is covered; scripts/i18n_frozen_renderers.py exempts that node and no other.
    //   * ooLive(el, null) releases el: a marker ooLiveHtml put there goes (one the page put there stays) and the nodes
    //     el held when it was first taken come back, so a button's static label returns to the walker, which still knows
    //     its English. A status line that held nothing is left empty.
    //   * A node something else has written since its last draw is dropped from the list and left as it is: its text
    //     is no longer this render's. A node that left the document is dropped too, so nothing is kept for nothing.
    //   * ooLive(el, null) on a node something else has written since its last draw leaves that write in place.
    //   * A node may be taken before it is attached (a row built, then appended): it is dropped as gone only once it
    //     has been seen in the document and left it, or if a language switch comes while it is still detached.
    //   * ooLiveHtml tells a foreign write by its text alone, so one that keeps the same text is overwritten at the
    //     next switch; and each repaint redraws the markup, so form state inside it is not kept.
    //   * A render that throws is caught for its node alone, so one surface cannot stop the others repainting.
    //   * An HTML host is marked, so the walker skips it while it is held. Other code drawing over it (a list drawn
    //     where its "Loading…" line was) is seen AT ONCE by a MutationObserver: the host is let go and its new content
    //     walked, so text that relies on the walker is translated now, not frozen until the next switch.
    const _ooLiveNodes = new Set();
    let _ooLiveObs = null;
    function _ooLiveWatch(el) {
      if (typeof MutationObserver !== "function") return;
      if (!_ooLiveObs) {
        _ooLiveObs = new MutationObserver((recs) => {
          for (const r of recs) {
            const el = r.target, s = el.__ooLive;
            if (s && s.html && _ooLiveNodes.has(el) && _ooLiveForeign(el, s)) _ooLiveDrop(el, false);
          }
        });
      }
      _ooLiveObs.observe(el, {childList: true});
    }
    function _ooLiveMark(el, s) {
      if (s.html) { el.setAttribute("data-i18n-dyn", ""); _ooLiveWatch(el); }
      else if (!s.hadMarker) el.removeAttribute("data-i18n-dyn");
    }
    function _ooLiveForeign(el, s) {   // something other than this render wrote el since its last draw
      return el.textContent !== s.drawn
        || (!s.html && (s.span.parentNode !== el || el.childNodes.length !== 1));
    }
    function _ooLiveDrop(el, restore) {
      const s = el.__ooLive;
      _ooLiveNodes.delete(el);
      if (!s) return;
      el.__ooLive = null;
      const unmarked = !s.hadMarker && el.hasAttribute("data-i18n-dyn");
      if (!s.hadMarker) el.removeAttribute("data-i18n-dyn");
      if (restore && !_ooLiveForeign(el, s)) el.replaceChildren(...s.saved);
      // what the walker skipped while el was marked is walked now (a restore is walked anyway: it is a child change)
      else if (unmarked && el.isConnected && window.OOI18N && typeof window.OOI18N.apply === "function") window.OOI18N.apply(el);
    }
    function _ooLiveDraw(el) {
      const s = el.__ooLive;
      const gen = s.gen;
      // A text render and an HTML render are kept under different names and called on different paths, so what an
      // ooLive render returns can only ever reach textContent (a static reader then sees that too, not one merged path).
      if (s.html) {
        const v = s.markup();
        // the render released or re-took its own node: what it returned is no longer the one to keep
        if (el.__ooLive !== s || s.gen !== gen) return;
        el.innerHTML = v == null ? "" : String(v);
      } else {
        const v = s.text();
        if (el.__ooLive !== s || s.gen !== gen) return;
        if (s.span.parentNode !== el || el.childNodes.length !== 1) el.replaceChildren(s.span);
        s.span.textContent = v == null ? "" : String(v);
      }
      // The TEXT is the fingerprint, also for HTML: the hover convention (app-boot.js) adds a class, and on SVG a role
      // and an aria-label, to every [title] it finds after the write, so comparing innerHTML would take that for a
      // foreign write and drop every titled node at the first switch. Nothing of ours changes the text.
      s.drawn = el.textContent;
    }
    function _ooLiveTake(el, text, markup) {   // one of the two renders is given, or neither to release
      if (!el) return;
      for (const n of Array.from(_ooLiveNodes)) {
        if (n === el || !n.__ooLive) continue;
        if (n.isConnected) n.__ooLive.seen = true;
        else if (n.__ooLive.seen) _ooLiveDrop(n, false);
      }
      if (text == null && markup == null) { if (el.__ooLive) _ooLiveDrop(el, true); return; }
      if (!el.__ooLive) {
        const span = document.createElement("span");
        span.setAttribute("data-i18n-dyn", "");
        el.__ooLive = {saved: Array.from(el.childNodes), hadMarker: el.hasAttribute("data-i18n-dyn"), span};
      }
      const s = el.__ooLive;
      Object.assign(s, {text: markup == null ? text : null, markup: markup == null ? null : markup, html: markup != null, gen: (s.gen || 0) + 1});
      _ooLiveMark(el, s);
      _ooLiveNodes.add(el);
      _ooLiveDraw(el);
      if (el.isConnected) s.seen = true;
    }
    function ooLive(el, render) { _ooLiveTake(el, render, null); }
    function ooLiveHtml(el, render) { _ooLiveTake(el, null, render); }
    function ooLiveRepaint() {
      for (const el of Array.from(_ooLiveNodes)) {
        const s = el.__ooLive;
        if (s && el.isConnected) s.seen = true;
        const gone = !s || !el.isConnected || _ooLiveForeign(el, s);
        if (gone) { _ooLiveDrop(el, false); continue; }
        try { _ooLiveDraw(el); }
        catch (e) { if (window.console) console.warn("ooLiveRepaint", e); }
      }
    }

    // WHERE THE PAGE CAME FROM, BESIDE THE SOURCE IT IS CREDITED TO (queue item 61, R635). A feed item's
    // link may redirect to another site, and the article is still the source's: this says so on the row
    // that credits the source. HTML, escaped here; empty unless the server said the host it was fetched
    // from is another site than the source's (`fetched_off_site` true: another registrable domain, so a
    // source's own subdomain is its site), so a row stored before the column existed, or one with nothing
    // to compare, says nothing rather than guessing. Led by " · ", so the source never reads as the fetcher.
    function ooFetchedOffSiteNote(a) {
      if (!a || a.fetched_off_site !== true || !a.fetched_host) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const why = t("This article is credited to the source, but the stored page was fetched from another site.");
      return ` · <span class="muted fetched-off-site" title="${esc(why)}">${esc(tf("fetched from {host}", {host: a.fetched_host}))}</span>`;
    }

    // ===================================================================== //
    //  COUNTRY AND LANGUAGE CODES ON SCREEN (ruling Q301 = c step 1, Q302's  //
    //  note, Q303, Q306, Q307, Q308)                                        //
    // ===================================================================== //
    //
    // WHAT THE READER SEES. Every surface that shows a country shows the
    // UPPERCASE ISO 3166-1 ALPHA-3 CODE, with the full country name in the
    // current UI language in the hover bubble. That is Q302 as the maintainer
    // wrote it: the option they picked was labelled "name only, the code in the
    // hover" and the note beside it inverts the label, so the note is the ruling.
    // Storage is untouched -- every payload still carries lowercase alpha-2, and
    // this layer converts on the way to the screen and nowhere else.
    //
    // THE HOVER COSTS NOTHING TO WIRE. `ooTipInit` (app-boot.js) marks EVERY
    // element carrying a non-empty `title` as `.oo-tip-target` and re-marks
    // anything added later through a MutationObserver -- so a `title=` written
    // here joins the invariant-#17 convention by construction, with no
    // registration and nothing for a future surface to forget.
    //
    // WHY THE TABLE IS DUPLICATED HERE. The browser cannot read
    // `src/catalog/countries.py`, and this must work offline with no request, so
    // the alpha-3 map exists twice. Two records of one fact disagree the moment
    // anything moves one of them, so the copy below is the Python module's
    // `_ISO3_TO_2_TEXT` VERBATIM -- same pairs, same order, same line breaks --
    // and `tests/test_country_display.py` compares the two TEXTS and fails
    // naming the pairs that differ. A copy plus a parity test is the enforcement;
    // the comment saying "kept in sync manually" is the thing that is never true.
    const _OO_ISO3_TO_2_TEXT = `
      afg:af alb:al dza:dz and:ad ago:ao atg:ag arg:ar arm:am aus:au aut:at aze:az bhs:bs
      bhr:bh bgd:bd brb:bb blr:by bel:be blz:bz ben:bj btn:bt bol:bo bih:ba bwa:bw bra:br
      brn:bn bgr:bg bfa:bf bdi:bi cpv:cv khm:kh cmr:cm can:ca caf:cf tcd:td chl:cl chn:cn
      col:co com:km cog:cg cod:cd cri:cr civ:ci hrv:hr cub:cu cyp:cy cze:cz dnk:dk dji:dj
      dma:dm dom:do ecu:ec egy:eg slv:sv gnq:gq eri:er est:ee swz:sz eth:et fji:fj fin:fi
      fra:fr gab:ga gmb:gm geo:ge deu:de gha:gh grc:gr grd:gd gtm:gt gin:gn gnb:gw guy:gy
      hti:ht hnd:hn hun:hu isl:is ind:in idn:id irn:ir irq:iq irl:ie isr:il ita:it jam:jm
      jpn:jp jor:jo kaz:kz ken:ke kir:ki prk:kp kor:kr kwt:kw kgz:kg lao:la lva:lv lbn:lb
      lso:ls lbr:lr lby:ly lie:li ltu:lt lux:lu mdg:mg mwi:mw mys:my mdv:mv mli:ml mlt:mt
      mhl:mh mrt:mr mus:mu mex:mx fsm:fm mda:md mco:mc mng:mn mne:me mar:ma moz:mz mmr:mm
      nam:na nru:nr npl:np nld:nl nzl:nz nic:ni ner:ne nga:ng mkd:mk nor:no omn:om pak:pk
      plw:pw pan:pa png:pg pry:py per:pe phl:ph pol:pl prt:pt qat:qa rou:ro rus:ru rwa:rw
      kna:kn lca:lc vct:vc wsm:ws smr:sm stp:st sau:sa sen:sn srb:rs syc:sc sle:sl sgp:sg
      svk:sk svn:si slb:sb som:so zaf:za ssd:ss esp:es lka:lk sdn:sd sur:sr swe:se che:ch
      syr:sy tjk:tj tza:tz tha:th tls:tl tgo:tg ton:to tto:tt tun:tn tur:tr tkm:tm tuv:tv
      uga:ug ukr:ua are:ae gbr:gb usa:us ury:uy uzb:uz vut:vu ven:ve vnm:vn yem:ye zmb:zm
      zwe:zw hkg:hk mac:mo pri:pr twn:tw pse:ps grl:gl xkx:xk ncl:nc pyf:pf abw:aw cuw:cw
      sxm:sx tca:tc vir:vi asm:as gum:gu mnp:mp vgb:vg cym:ky bmu:bm fro:fo gib:gi imn:im
      ala:ax aia:ai ata:aq atf:tf blm:bl bes:bq bvt:bv cck:cc cok:ck cxr:cx esh:eh flk:fk
      guf:gf ggy:gg glp:gp sgs:gs hmd:hm iot:io jey:je maf:mf mtq:mq msr:ms nfk:nf niu:nu
      spm:pm pcn:pn reu:re shn:sh sjm:sj tkl:tk umi:um vat:va wlf:wf myt:yt
    `;
    const OO_ISO3_TO_ISO2 = {};
    const OO_ISO2_TO_ISO3 = {};
    _OO_ISO3_TO_2_TEXT.split(/\s+/).forEach((pair) => {
      if (!pair) return;
      const [a3, a2] = pair.split(":");
      if (!a3 || !a2) return;
      OO_ISO3_TO_ISO2[a3] = a2;
      OO_ISO2_TO_ISO3[a2] = a3;
    });

    // The four values the catalogues legitimately store that are NOT ISO
    // countries, in the alpha-3 form Q303 ruled. `xk` resolves through the table
    // above anyway (the World Bank's XKX is in it); it is listed so the DISCLOSED
    // set is one object a reader can check against the ruling.
    const OO_SPECIAL_ALPHA3 = { eu: "EUU", int: "INT", xk: "XKX", an: "ANT" };
    const OO_NON_ISO_ALPHA3 = { EUU: 1, INT: 1, XKX: 1, ANT: 1 };
    // `uk` is the law catalogue's jurisdiction spelling and is not an ISO alpha-2;
    // Q303 names GBR as its alpha-3. The other two are the shorthands the source
    // catalogue's own name index already resolves server-side, mirrored here so a
    // value typed into a filter box behaves the same on both sides.
    const OO_COUNTRY_ALIASES = { uk: "gb", usa: "us", uae: "ae", drc: "cd" };

    // THE TWO CODES CLDR ANSWERS WRONGLY, measured in Chromium rather than assumed.
    // `Intl.DisplayNames(…,{type:"region"}).of("AN")` returns **Curaçao**: CLDR aliases
    // the withdrawn Netherlands Antilles code to its successor territory, so the hover
    // named a DIFFERENT place than the code means -- while `countries.SPECIAL_CODES`
    // server-side had it right all along, which is the tell: the two halves of one
    // helper disagreed about one value. `INT` is not a region code at all (regions are
    // two-alpha or three-digit), so the lookup throws and the name was simply absent,
    // leaving a code with a disclosure and nothing to disclose it ABOUT.
    //
    // `eu` and `xk` are deliberately NOT here. CLDR names both correctly and in every
    // UI locale; an English table beside it would be a downgrade, and a table that
    // duplicates a correct source is a second place to forget to update.
    const OO_CLDR_WRONG_ABOUT = { an: "Netherlands Antilles", int: "International" };

    // lowercase alpha-2 for any stored or displayed country value, or "" when we
    // cannot read it. This is the SINGLE place a code changes shape, so a caller
    // that needs alpha-2 for `Intl.DisplayNames`, for a flag, or for a GeoJSON key
    // never re-derives it -- the recorded "two records of one constraint" trap.
    function ooCountryAlpha2(value) {
      const raw = String(value == null ? "" : value).trim().toLowerCase();
      if (!raw) return "";
      if (OO_COUNTRY_ALIASES[raw]) return OO_COUNTRY_ALIASES[raw];
      if (raw.length === 2) return raw;
      if (OO_ISO3_TO_ISO2[raw]) return OO_ISO3_TO_ISO2[raw];
      // A special's alpha-3 maps back to the alpha-2 the store holds.
      const specials = Object.keys(OO_SPECIAL_ALPHA3);
      for (let i = 0; i < specials.length; i++) {
        if (OO_SPECIAL_ALPHA3[specials[i]] === raw.toUpperCase()) return specials[i];
      }
      return "";
    }

    // THE KEY a map or a lookup table uses for a payload's `country` (S05-02 S2). The JSON
    // now carries alpha-3 (Q304) while the polygons, the `names`/`values` tables and
    // Intl.DisplayNames key on alpha-2, so a surface that indexed by `r.country` raw would
    // have drawn nothing and said nothing. An unreadable value keeps its own lowercased
    // text rather than collapsing to "" -- two junk codes must not share one empty key.
    function ooCountryKey(value) {
      return ooCountryAlpha2(value) || String(value == null ? "" : value).trim().toLowerCase();
    }

    // UPPERCASE alpha-3 -- what goes ON SCREEN. An unreadable value comes back
    // stripped but otherwise unchanged, matching the server helper's contract:
    // legacy or junk data stays VISIBLE rather than being masked by a fabricated
    // code or blanked into "this source has no country", which is a different claim.
    function ooCountryCode(value) {
      const raw = String(value == null ? "" : value).trim();
      if (!raw) return "";
      const a2 = ooCountryAlpha2(raw);
      if (a2) {
        if (OO_SPECIAL_ALPHA3[a2]) return OO_SPECIAL_ALPHA3[a2];
        if (OO_ISO2_TO_ISO3[a2]) return OO_ISO2_TO_ISO3[a2].toUpperCase();
      }
      const up = raw.toUpperCase();
      if (OO_NON_ISO_ALPHA3[up]) return up;
      if (OO_ISO3_TO_ISO2[raw.toLowerCase()]) return up;
      return raw;
    }

    // Three-state, so a caller never re-derives it from the shape of the string:
    // "iso" | "non-iso" | "unresolved". One field rather than two booleans,
    // because two booleans can disagree and a reader then has to pick one.
    function ooCountryKind(value) {
      const code = ooCountryCode(value);
      if (!code) return "unresolved";
      const up = code.toUpperCase();
      if (OO_NON_ISO_ALPHA3[up]) return "non-iso";
      if (OO_ISO3_TO_ISO2[up.toLowerCase()]) return "iso";
      return "unresolved";
    }

    // A source's shown name (row 71): a name that is only a Wikidata identifier ("Q11858063") reads as its domain
    // ("epari.fi"), the identifier kept for the hover. The stored name is not changed. Returns {label, qid}.
    const OO_BARE_QID = /^\s*[Qq]\d+\s*$/;
    function ooSourceName(s) {
      const name = (s && s.name) || "";
      const domain = (s && s.domain) || "";
      if (OO_BARE_QID.test(name) && domain) return {label: domain, qid: name.trim().toUpperCase()};
      return {label: name || domain, qid: ""};
    }

    // The full country name in the CURRENT UI language -- the hover's payload.
    // `ooRegionName` (app-map.js) owns the CLDR lookup and is reached through the
    // derived alpha-2, never the alpha-3, because `Intl.DisplayNames({type:
    // "region"})` accepts alpha-2 and M49 ONLY and answers an alpha-3 by handing
    // the input straight back -- a silent miss, not an error.
    function ooCountryName(value, fallback) {
      const a2 = ooCountryAlpha2(value);
      const fb = fallback == null ? "" : String(fallback);
      if (!a2) return fb;
      if (OO_CLDR_WRONG_ABOUT[a2]) {
        const tt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
        return tt(OO_CLDR_WRONG_ABOUT[a2]);
      }
      if (typeof ooRegionName === "function") return ooRegionName(a2, fb || ooCountryCode(value));
      return fb || ooCountryCode(value);
    }

    // The hover STRING. The name, plus Q303's disclosure when the code is not an
    // ISO one, plus an honest line when we could not read the value at all --
    // an unreadable code with a silent hover reads as a code we stand behind.
    function ooCountryTitle(value) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const kind = ooCountryKind(value);
      if (kind === "unresolved") {
        const raw = String(value == null ? "" : value).trim();
        return raw ? t("not a recognised country code") : "";
      }
      const name = ooCountryName(value, "");
      const code = ooCountryCode(value);
      const label = name && name !== code ? name : code;
      return kind === "non-iso" ? label + " \u2014 " + t("not an ISO code") : label;
    }

    // A Place's `kind` is OpenStreetMap's own `place=*` word, stored verbatim (`city`, `hamlet`,
    // `isolated_dwelling` ...), and it is shown in the INTERFACE language (R71 b, item 14). The
    // words are OSM's fixed vocabulary, so each is a keyed string; a kind this table does not
    // know -- a `key=value` tag of a non-place object, or a word OSM adds later -- is returned
    // as OSM wrote it, never guessed at. `title` is the hover: the word as OpenStreetMap wrote
    // it, so a translation never hides what the data says. An absent kind stays absent.
    function ooPlaceKind(kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const raw = kind == null ? "" : String(kind).trim();
      if (!raw) return { text: "", title: "" };
      const words = {
        country: t("country"), state: t("state"), region: t("region"), province: t("province"),
        district: t("district"), county: t("county"), municipality: t("municipality"),
        city: t("city"), borough: t("borough"), suburb: t("suburb"), quarter: t("quarter"),
        neighbourhood: t("neighbourhood"), city_block: t("city block"), plot: t("plot"),
        town: t("town"), village: t("village"), hamlet: t("hamlet"),
        isolated_dwelling: t("isolated dwelling"), farm: t("farm"), allotments: t("allotments"),
        continent: t("continent"), archipelago: t("archipelago"), island: t("island"),
        islet: t("islet"), square: t("square"), locality: t("locality"), sea: t("sea"),
        ocean: t("ocean"), "boundary=administrative": t("administrative area"),
      };
      const label = Object.prototype.hasOwnProperty.call(words, raw) ? words[raw] : "";
      if (!label) return { text: raw, title: "" };
      return { text: label, title: tf("OpenStreetMap's word: {kind}", { kind: "\u2068" + raw + "\u2069" }) };
    }

    // ONE renderer, so no surface re-derives the pair. Returns the escaped HTML
    // for a single country: the CODE visible, the localised NAME in the hover.
    // `opts.cls` adds a class; `opts.empty` is what an absent value renders as
    // (default ""), because an absent country and an unreadable one are different
    // facts and only the caller knows which blank it wants.
    function ooCountryCell(value, opts) {
      const o = opts || {};
      const code = ooCountryCode(value);
      if (!code) return o.empty == null ? "" : esc(o.empty);
      const title = ooCountryTitle(value);
      const cls = o.cls ? ` class="${esc(o.cls)}"` : "";
      const ti = title ? ` title="${esc(title)}"` : "";
      return `<span${cls}${ti}>${esc(code)}</span>`;
    }

    // A statistics AREA: a country, or one of a producer's own PUBLISHED AGGREGATES
    // (the World Bank's WLD/HIC/EAS, USGS's WLD). Only the server can tell the two
    // apart -- it holds the aggregate table read off the live API
    // (`src/catalog/aggregates.py`) -- so it sends its `classify_ref_area` answer beside
    // the code (`area_kind`, `area_name`) and this renders THAT, rather than keeping a
    // third copy of the list here. A country goes through `ooCountryCell` unchanged.
    // An aggregate keeps its code on screen and discloses what it is in the hover;
    // before this it went through the country cell and hovered "not a recognised
    // country code", which is a different claim -- that we could not read it
    // (2026-09-26 click-through, defects L9/L13). "World" is a keyed string. NOT CLDR's
    // M49 `001`: measured in Chromium, a build without region display data hands `001`
    // straight back (the hover read "001 — published aggregate"), and English CLDR says
    // "world" in lower case where it does name it. The producer's name arrives in
    // English ("High income") and goes through t() HERE, the one place every caller
    // shares: the tables each t()'d it themselves (W8, R6), and the statistics level
    // map, which did not, hovered "High income — agrégat publié" (2026-09-27 re-walk,
    // L-5). A name with no key falls through as published; t() of a name a caller
    // already translated finds no key and returns it unchanged.
    function ooAreaCell(value, kind, name, opts) {
      if (kind !== "aggregate") return ooCountryCell(value, opts);
      const code = String(value == null ? "" : value).trim().toUpperCase();
      if (!code) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const o = opts || {};
      const shown = code === "WLD" ? t("World") : (name ? t(name) : "");
      const title = (shown ? shown + " — " : "") + t("published aggregate");
      const cls = o.cls ? ` class="${esc(o.cls)}"` : "";
      return `<span${cls} title="${esc(title)}">${esc(code)}</span>`;
    }

    // Q308: order by LOCALISED NAME, with the code as the secondary key so the
    // order is total and stable for two countries whose names have not loaded.
    // `localeCompare` is given the UI locale, or sorting "Ägypten" in German puts
    // it after "Zypern".
    function ooCountryCompare(a, b) {
      const lc = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      const na = ooCountryName(a, "") || ooCountryCode(a) || String(a || "");
      const nb = ooCountryName(b, "") || ooCountryCode(b) || String(b || "");
      return na.localeCompare(nb, lc) || ooCountryCode(a).localeCompare(ooCountryCode(b));
    }

    // Q307: the flag emoji is DERIVED, never stored. Regional-indicator letters
    // are built from the alpha-2, so an alpha-3 on screen still gets its flag;
    // anything with no alpha-2 (INT, an unreadable value) gets the globe, which
    // is what the agenda already did for the non-ISO entities.
    function ooCountryFlag(value) {
      // An ABSENT country renders NOTHING. The globe means "an entity with no flag"
      // (INT, an unreadable code); returning it for an empty value would put a
      // fabricated "international" marker on every row that simply has no country --
      // the absent-versus-unreadable distinction, one glyph wide. `agFlag` had this
      // guard and dropping it on the way into the shared helper is what a node run
      // caught before any surface was rewired.
      if (value == null || String(value).trim() === "") return "";
      const a2 = ooCountryAlpha2(value).toUpperCase();
      if (/^[A-Z]{2}$/.test(a2)) {
        return String.fromCodePoint(...[...a2].map((ch) => 0x1F1E6 + ch.charCodeAt(0) - 65));
      }
      return "\u{1F310}";
    }

    // ---- Language codes on screen (Q306 = b, the DISPLAY step) ------------ //
    //
    // The same two-sided shape as countries: storage stays ISO 639-1, the screen
    // reads ISO 639-2/3. The table is `src/catalog/languages.py`'s
    // `_ISO1_TO_3_TEXT` VERBATIM and `tests/test_country_display.py` compares the
    // two texts, for the reason spelled out above the country table.
    //
    // NOT CONVERTED, each on purpose: a Wikipedia EDITION code (`enwiki`,
    // `simple`, `zh-yue`) names a wiki and not a language; the native-name
    // switcher (invariant #15) and the edition pickers (invariant #1) show NAMES
    // and are untouched; and every `Intl`/BCP-47/`lang=` boundary keeps 639-1,
    // which is why `ooLangStorage` exists beside `ooLangCode`.
    const _OO_ISO1_TO_3_TEXT = `
      aa:aar ab:abk ae:ave af:afr ak:aka am:amh an:arg ar:ara as:asm av:ava ay:aym az:aze
      ba:bak be:bel bg:bul bi:bis bm:bam bn:ben bo:bod br:bre bs:bos
      ca:cat ce:che ch:cha co:cos cr:cre cs:ces cu:chu cv:chv cy:cym
      da:dan de:deu dv:div dz:dzo
      ee:ewe el:ell en:eng eo:epo es:spa et:est eu:eus
      fa:fas ff:ful fi:fin fj:fij fo:fao fr:fra fy:fry
      ga:gle gd:gla gl:glg gn:grn gu:guj gv:glv
      ha:hau he:heb hi:hin ho:hmo hr:hrv ht:hat hu:hun hy:hye hz:her
      ia:ina id:ind ie:ile ig:ibo ii:iii ik:ipk io:ido is:isl it:ita iu:iku
      ja:jpn jv:jav
      ka:kat kg:kon ki:kik kj:kua kk:kaz kl:kal km:khm kn:kan ko:kor kr:kau ks:kas
      ku:kur kv:kom kw:cor ky:kir
      la:lat lb:ltz lg:lug li:lim ln:lin lo:lao lt:lit lu:lub lv:lav
      mg:mlg mh:mah mi:mri mk:mkd ml:mal mn:mon mr:mar ms:msa mt:mlt my:mya
      na:nau nb:nob nd:nde ne:nep ng:ndo nl:nld nn:nno no:nor nr:nbl nv:nav ny:nya
      oc:oci oj:oji om:orm or:ori os:oss
      pa:pan pi:pli pl:pol ps:pus pt:por
      qu:que
      rm:roh rn:run ro:ron ru:rus rw:kin
      sa:san sc:srd sd:snd se:sme sg:sag si:sin sk:slk sl:slv sm:smo sn:sna so:som
      sq:sqi sr:srp ss:ssw st:sot su:sun sv:swe sw:swa
      ta:tam te:tel tg:tgk th:tha ti:tir tk:tuk tl:tgl tn:tsn to:ton tr:tur ts:tso
      tt:tat tw:twi ty:tah
      ug:uig uk:ukr ur:urd uz:uzb
      ve:ven vi:vie vo:vol
      wa:wln wo:wol
      xh:xho
      yi:yid yo:yor
      za:zha zh:zho zu:zul
    `;
    const OO_LANG1_TO_3 = {};
    const OO_LANG3_TO_1 = {};
    _OO_ISO1_TO_3_TEXT.split(/\s+/).forEach((pair) => {
      if (!pair) return;
      const [a1, a3] = pair.split(":");
      if (!a1 || !a3) return;
      OO_LANG1_TO_3[a1] = a3;
      OO_LANG3_TO_1[a3] = a1;
    });

    // Bare 639-1 base: lowercased, region/script stripped. Mirrors
    // `src.analytics.managed.normalize_lang`, which is the house rule for what a
    // language KEY is -- `Article.language` is stored raw from `<html lang>`, so
    // `en-US` is an ordinary value and not a defect.
    function ooLangBase(value) {
      return String(value == null ? "" : value).trim().toLowerCase().replace(/_/g, "-").split("-")[0];
    }

    // The code a PERSON sees: ISO 639-2/3. An unrecognised value passes through
    // stripped, never blanked -- an article whose language we cannot read is a
    // different fact from an article with no language.
    function ooLangCode(value) {
      const raw = String(value == null ? "" : value).trim();
      if (!raw) return "";
      const base = ooLangBase(raw);
      if (OO_LANG1_TO_3[base]) return OO_LANG1_TO_3[base];
      if (OO_LANG3_TO_1[base]) return base;
      return raw;
    }

    // Back to the 639-1 every `Intl`/BCP-47 boundary needs. "" when there is no
    // two-letter answer (`pcm`, `yue`, `tet` are real catalogue values with none),
    // so a caller shows the code rather than an invented tag.
    function ooLangStorage(value) {
      const base = ooLangBase(value);
      if (!base) return "";
      if (OO_LANG1_TO_3[base]) return base;
      return OO_LANG3_TO_1[base] || "";
    }

    // The localised language NAME -- the hover's payload, the mirror of
    // `ooCountryName`. Reached through the derived 639-1, because
    // `Intl.DisplayNames({type:"language"})` wants a BCP-47 tag and hands a
    // three-letter code straight back.
    function ooLangDisplayName(value, fallback) {
      const a1 = ooLangStorage(value);
      const fb = fallback == null ? "" : String(fallback);
      if (!a1) return fb || ooLangCode(value);
      if (typeof ooLangName === "function") return ooLangName(a1, fb || ooLangCode(value));
      return fb || ooLangCode(value);
    }

    // ONE renderer: the 639-2/3 code visible, the localised name in the hover.
    function ooLangCell(value, opts) {
      const o = opts || {};
      const code = ooLangCode(value);
      if (!code) return o.empty == null ? "" : esc(o.empty);
      const name = ooLangDisplayName(value, "");
      const cls = o.cls ? ` class="${esc(o.cls)}"` : "";
      const ti = name && name !== code ? ` title="${esc(name)}"` : "";
      return `<span${cls}${ti}>${esc(code)}</span>`;
    }

    // ===================================================================== //
    //  Frontend error capture (recursive-augmentation log #1) — turns the    //
    //  "browser-unverified" debt into an OBSERVABLE feed: window.onerror,     //
    //  unhandledrejection, and failed/5xx fetches are reported (throttled) to //
    //  the local rolling log so a `t is not defined` or a dead click shows in //
    //  the debug bundle instead of the maintainer finding it one tab at a     //
    //  time. Loopback-only, no PII by contract (error text + which function / //
    //  endpoint only — never anything the user typed). Best-effort; a broken  //
    //  reporter must NEVER break the app or loop on its own failure.          //
    // ===================================================================== //
    const _OO_ERR_EP = "/api/diagnostics/frontend-error";
    const _ooErrSeen = new Map();   // signature -> last-sent ms (client-side throttle)
    // "Raw" = not this reporter's own wrapping; it is the page's fetch, so it carries the row 1078 token (/static/oo-token.js).
    const _ooRawFetch = window.fetch ? window.fetch.bind(window) : null;
    function _ooReportError(kind, message, source, endpoint, lineno) {
      try {
        if (!_ooRawFetch) return;
        // The words are sent WHOLE: the server takes the passphrases out of them and only then cuts (a text cut here can
        // split a passphrase, and the half that is left is no shape of it the scrub recognises).
        const msg = String(message == null ? "" : message);
        const sig = kind + "|" + msg.slice(0, 120) + "|" + (source || "");
        const now = Date.now();
        const last = _ooErrSeen.get(sig);
        if (last != null && (now - last) < 5000) return;   // throttle identical
        if (_ooErrSeen.size > 200) _ooErrSeen.clear();
        _ooErrSeen.set(sig, now);
        let lang = null;
        try { lang = (window.OOI18N && OOI18N.current && OOI18N.current()) || null; } catch (e) {}
        const body = {kind: String(kind).slice(0, 40), message: msg};
        // Without the query and the fragment: what was typed into the address bar rides in them (the server cuts them too).
        const noQuery = (u) => String(u).split(/[?#]/)[0];
        if (source) body.source = noQuery(source);
        if (endpoint) body.endpoint = noQuery(endpoint);
        if (lineno != null) body.lineno = lineno | 0;
        if (lang) body.ui_lang = String(lang).slice(0, 16);
        // Use the RAW fetch so the wrapper below can't recurse on this very POST.
        _ooRawFetch(_OO_ERR_EP, {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body), keepalive: true,
        }).catch(() => {});
      } catch (e) { /* a broken reporter must never break the app */ }
    }
    window.addEventListener("error", (e) => {
      // Element/resource load errors have no `.error`; script errors do.
      const m = (e && e.error && e.error.stack) ? String(e.error.stack).split("\n").slice(0, 3).join(" | ")
               : (e && e.message) || "error";
      const src = e && e.filename ? (e.filename + (e.lineno ? ":" + e.lineno : "")) : null;
      _ooReportError("error", m, src, null, e && e.lineno);
    });
    window.addEventListener("unhandledrejection", (e) => {
      const r = e && e.reason;
      const m = r && r.stack ? String(r.stack).split("\n").slice(0, 3).join(" | ")
              : String(r && r.message ? r.message : r);
      _ooReportError("unhandledrejection", m, null, null, null);
    });
    // Wrap the global fetch to catch NETWORK failures + 5xx (a 4xx is often the
    // correct answer and the backend already logs it, so we don't double-report it).
    // The report POST itself uses the raw fetch above, so it can't recurse here.
    if (_ooRawFetch) {
      window.fetch = function (input, init) {
        const url = (typeof input === "string") ? input : (input && input.url) || "";
        const p = _ooRawFetch(input, init);
        if (url && url.indexOf(_OO_ERR_EP) === -1) {
          p.then((res) => {
            if (res && res.status >= 500) _ooReportError("fetch-5xx", res.status + " " + res.statusText, null, url, null);
          }, (err) => {
            _ooReportError("fetch-failed", (err && err.message) || "network error", null, url, null);
          });
        }
        return p;
      };
    }

    // ONE translatable frame for the ~36 distinct "<Verb> failed: <detail>"
    // toasts scattered through this file.
    //
    // WHY A TEMPLATE AND NOT 36 KEYED SENTENCES: a plain toast whose message
    // is a WHOLE literal is reachable by i18n.js's DOM walker (the toast node
    // lands in #toast, which is neither SKIP-listed nor data-i18n-dyn), so it
    // translates on the next tick if a key exists. A CONCATENATED message is
    // not: the text node is "Save failed: NetworkError", which can never match
    // a static key. So these genuinely need an explicit lookup -- and the
    // honest shape is OOI18N.tf's: the KEY is a fixed template ("{action}
    // failed: {error}", keyable x12) and the values are DATA interpolated
    // AFTER translation, so the FRAME translates and the error text does not.
    // The template is passed WHOLE at each call site ("Save failed: {error}")
    // rather than assembled from a bare action noun. Two reasons, both
    // load-bearing:
    //   * GRAMMAR. 18 of the 36 action words already exist as keys, but as
    //     BUTTON LABELS in the imperative ("Save" -> fr "Enregistrer").
    //     Reusing one as a sentence subject yields "Échec de Enregistrer" --
    //     wrong in every language with case or article agreement. A full
    //     sentence per action translates naturally everywhere.
    //   * GREPPABILITY. The literal stays in the source, so the i18n audit
    //     (and any future widened gate) can still find it; a key built by
    //     string concatenation would be invisible to static analysis.
    // The error detail stays DATA, interpolated after translation.
    // NB: dereferenced as window.OOI18N.tf, not the bare global OOI18N. The
    // surrounding file's older `(window.OOI18N && OOI18N.tf)` idiom relies on
    // a browser aliasing window properties into global scope -- true in a
    // page, but it makes the helper untestable outside one and breaks the
    // moment this runs in a module scope. Same behaviour, no ambient
    // assumption.
    // _tfn(): tf() for a template whose count chooses a plural form (2026-11-14). The same
    // lookup as OOI18N.tf, reachable from any file (the older call sites define tf locally),
    // with the same placeholder fallback when the engine is absent.
    function _tfn(template, vars) {
      const i18n = (typeof window !== "undefined" && window.OOI18N) || null;
      if (i18n && i18n.tf) return i18n.tf(template, vars);
      return String(template).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null ? String(vars[k]) : m));
    }

    function _failMsg(template, err) {
      const i18n = (typeof window !== "undefined" && window.OOI18N) || null;
      const F = (i18n && i18n.tf)
        ? i18n.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const detail = (err && err.message) ? err.message : String(err == null ? "" : err);
      return F(template, { error: typeof ooFetchModeWords === "function" ? ooFetchModeWords(detail) : detail });
    }

    // Row 1489: the request that checks or imports a signed JSON file, holding the file's own text as "bundle". Parsed and
    // written again it would lose the fact that a field was given twice (JSON.parse keeps the last), which the server
    // refuses. Throws unless the text is exactly one JSON value, so nothing in it can close "bundle" or add a field beside it.
    function signedFileBody(text, extra) {
      JSON.parse(text);
      const more = Object.entries(extra || {}).map(([k, v]) => "," + JSON.stringify(k) + ":" + JSON.stringify(v)).join("");
      return '{"bundle":' + text + more + "}";
    }

    function toast(msg, kind="ok", onClick=null) {
      const n = document.createElement("div");
      n.className = "note " + kind; n.textContent = msg;
      if (onClick) {  // a clickable toast acts as a shortcut to what it announces
        n.style.cursor = "pointer";
        n.title = "Click to open";
        n.setAttribute("role", "button");
        n.addEventListener("click", () => { try { onClick(); } finally { n.remove(); } });
      }
      $("toast").appendChild(n);
      // Stay on screen at least a few seconds; errors/warnings linger longer (they carry
      // failure info the user needs to read), and hovering or keyboard-focusing the message
      // PAUSES the auto-dismiss so it is never lost mid-read (resumes with a short grace on
      // leave). Floor of 4 s so no message ever flashes.
      const base = kind === "err" ? 9000 : kind === "warn" ? 7000 : 5000;
      const dur = Math.max(4000, onClick ? Math.max(base, 8000) : base);
      n.tabIndex = 0;  // focusable so keyboard users get the same hover-pause
      let timer = setTimeout(() => n.remove(), dur);
      const pause = () => clearTimeout(timer);
      const resume = () => { clearTimeout(timer); timer = setTimeout(() => n.remove(), 1500); };
      n.addEventListener("mouseenter", pause);
      n.addEventListener("mouseleave", resume);
      n.addEventListener("focusin", pause);
      n.addEventListener("focusout", resume);
    }

    // -- Background-activity indicator -------------------------------------- //
    // Honest "the app is doing something" signal in the top bar. Sources:
    //   * in-flight requests -- every backend call goes through api(), so a counter
    //     there lights a "Working…" spinner for ANY action, app-wide. Shown only
    //     after a short delay so fast status polls don't flicker the chrome.
    //   * background work -- a running scrape (scheduler status .active) shows a
    //     persistent "Collecting… <host>" chip; the host is the URL being fetched
    //     right now (live, truncated). Click the chip for a vitals popover.
    let _inflight = 0, _bg = null, _spinTimer = null, _curHost = null;
    // The running pass's position ({done, total}) while one is being collected, set by
    // _pollVitals from /api/scheduler/activity. The chip is COMPOSED from it here: the
    // poll used to write "Collecting 3/10…" into the chip and then call _paintActivity,
    // which wrote `_bg` straight over it, so the count never reached the screen -- and it
    // was an English sentence with raw numbers besides (click-through B17, T10).
    let _bgProgress = null;
    // Last known network state (airplane mode). Default true (online): never paint
    // "paused" until we actually learn we are offline (no fabricated status either way).
    let _netOnline = true;
    let _wikiNetSeen = null;      // the online state last PAINTED; null until the first paint
    // Separate from _netOnline above: whether that value (and the #net-toggle
    // `off` class) reflect a REAL answer from the backend, set only inside
    // _paintNetwork(). toggleNetwork() reads this so a click can never trust a
    // guess as if it were a confirmed state (P0 audit §0c, below).
    let _netStateKnown = false;
    // The app ALWAYS boots with the network kill switch engaged (airplane mode
    // engaged at boot -- CLAUDE.md non-negotiable, main.py). The very first REAL
    // confirmation of that (GET /api/system/network, via the adaptive poll) can
    // take ~5s after DOMContentLoaded -- queued behind ~30 other boot calls --
    // and until it lands the button carried NO state signal at all (measured
    // median 4887ms; audit §0c). Paint the known-offline default the instant
    // this script runs so the button is never in that signal-less state; this
    // is a same-tick, no-network, best-KNOWN-default paint, not a claim of a
    // confirmed answer -- _netStateKnown stays false, so toggleNetwork() below
    // still resolves the truth on demand rather than trusting this alone.
    // Named (rather than an anonymous IIFE) so a test can extract and re-run it.
    function _paintNetToggleBootDefault() {
      const b = document.getElementById("net-toggle");
      if (!b) return;
      b.classList.add("off");
      const p = document.getElementById("net-plane");
      if (p) p.setAttribute("fill", "currentColor");
    }
    _paintNetToggleBootDefault();
    function _paintActivity() {
      const el = $("activity"); if (!el) return;
      const host = $("activity-host");
      const T = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_bg) {
        // Airplane mode trips the kill switch, so a "background pass" while offline
        // is actually PAUSED — show that honestly (grounded, not the active green),
        // never a fabricated "Collecting…".
        const paused = (_netOnline === false);
        el.hidden = false;
        el.classList.toggle("bg", !paused);
        el.classList.toggle("paused", paused);
        const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        $("activity-label").textContent = paused ? T("Collecting paused…")
          : _bgProgress ? TF("Collecting {done}/{total}…",
              {done: fmtNum(_bgProgress.done, 0), total: fmtNum(_bgProgress.total, 0)})
          : T(_bg);
        host.textContent = paused ? "" : (_curHost || "");
      }
      else if (_inflight > 0) { el.hidden = false; el.classList.remove("bg"); el.classList.remove("paused");
        $("activity-label").textContent = T("Working…"); host.textContent = ""; }
      else { el.hidden = true; el.classList.remove("paused"); host.textContent = ""; }
      // Row 1131: the hover carries the chip's words (its label and host), which a narrow chip or a cut label does not show.
      // The chip is marked data-i18n-dyn, so this title is written here, in the page's language, on every paint.
      const said = el.hidden ? "" : [$("activity-label").textContent, host.textContent].filter(Boolean).join(" ");
      el.title = (said ? said + " · " : "") + T("Activity & vitals — click to open the task manager");
      // Its accessible name stays constant (a focused chip is not re-read on every progress tick); the words are its content.
      el.setAttribute("aria-label", T("Activity & vitals — click to open the task manager"));
    }
    function _bumpInflight(d) {
      _inflight = Math.max(0, _inflight + d);
      if (_inflight > 0 && !_bg) {
        if (!_spinTimer) _spinTimer = setTimeout(() => { _spinTimer = null; _paintActivity(); }, 350);
      } else {
        if (_spinTimer) { clearTimeout(_spinTimer); _spinTimer = null; }
        _paintActivity();
      }
    }
    function setBackgroundActivity(label) {
      const next = label || null;
      if (next === _bg) return;
      _bg = next; if (!_bg) { _curHost = null; _bgProgress = null; }
      _paintActivity();
      if (!_bg) _bumpInflight(0);   // re-evaluate any still-pending in-flight spinner
      _ensureVitalsPoll();
    }
    // ---- Permanent top-bar language switcher (flag = convention, native name = truth) ---- //
    const LANGS_12 = [
      ["en", "\u{1F1EC}\u{1F1E7}", "English"],   ["fr", "\u{1F1EB}\u{1F1F7}", "Fran\u00e7ais"],
      ["es", "\u{1F1EA}\u{1F1F8}", "Espa\u00f1ol"],   ["de", "\u{1F1E9}\u{1F1EA}", "Deutsch"],
      ["zh", "\u{1F1E8}\u{1F1F3}", "\u4e2d\u6587"],       ["hi", "\u{1F1EE}\u{1F1F3}", "\u0939\u093f\u0928\u094d\u0926\u0940"],
      ["ar", "\u{1F1F8}\u{1F1E6}", "\u0627\u0644\u0639\u0631\u0628\u064a\u0629"],  ["bn", "\u{1F1E7}\u{1F1E9}", "\u09ac\u09be\u0982\u09b2\u09be"],
      ["ru", "\u{1F1F7}\u{1F1FA}", "\u0420\u0443\u0441\u0441\u043a\u0438\u0439"],  ["pt", "\u{1F1F5}\u{1F1F9}", "Portugu\u00eas"],
      ["id", "\u{1F1EE}\u{1F1E9}", "Bahasa Indonesia"], ["ja", "\u{1F1EF}\u{1F1F5}", "\u65e5\u672c\u8a9e"],
    ];
    function _paintLangButton() {
      const c = (window.OOI18N && OOI18N.current()) || "en";
      const row = LANGS_12.find(l => l[0] === c) || LANGS_12[0];
      const f = document.getElementById("lang-flag"), k = document.getElementById("lang-code");
      if (f) f.textContent = row[1];
      if (k) k.textContent = row[0].toUpperCase();
    }
    function toggleLangMenu(ev) {
      ev.stopPropagation();
      const menu = document.getElementById("lang-menu");
      if (!menu.hidden) { menu.hidden = true; return; }
      const cur = (window.OOI18N && OOI18N.current()) || "en";
      menu.innerHTML = LANGS_12.map(([code, flag, native]) =>
        `<div role="menuitem" tabindex="0" data-lang="${code}"
              style="display:flex;align-items:center;gap:9px;padding:7px 12px;border-radius:7px;cursor:pointer${code === cur ? ";font-weight:700" : ""}"
              data-on-click="pickLang('${code}')" data-on-key="Enter" data-on-keydown="pickLang('${code}')">
           <span aria-hidden="true">${flag}</span><span>${esc(native)}</span>
           ${code === cur ? '<span style="margin-inline-start:auto">\u2713</span>' : ""}</div>`).join("");
      const r = ev.currentTarget.getBoundingClientRect();
      menu.style.top = (r.bottom + 6) + "px";
      const rtl = document.documentElement.dir === "rtl";
      menu.style.left = rtl ? (r.left) + "px" : "";
      menu.style.right = rtl ? "" : (window.innerWidth - r.right) + "px";
      menu.hidden = false;
      const closer = (e) => { if (!menu.contains(e.target)) { menu.hidden = true; document.removeEventListener("click", closer, true); } };
      document.addEventListener("click", closer, true);
    }
    async function pickLang(code) {
      document.getElementById("lang-menu").hidden = true;
      if (window.OOI18N) await OOI18N.setLang(code);
      const sel = document.getElementById("oo-lang-select");
      if (sel) sel.value = code;   // Settings stays in sync
      _paintLangButton();
    }
    _paintLangButton();
    // A language picked in ANOTHER tab of this origin (a second app window, or the /tasks
    // page, which has its own menu) arrives as a `storage` event, which fires only in the
    // origin's OTHER tabs. Without this listener this tab kept its language until a
    // reload, while the shared key already named the new one. Compared with the page's own
    // <html lang> rather than OOI18N.current(): that reads the same key, which already
    // holds the new value when the event lands. The same listener /tasks carries.
    window.addEventListener("storage", (e) => {
      if (e.key !== "oo.lang" || !e.newValue || e.newValue === document.documentElement.lang) return;
      pickLang(e.newValue);
    });

    // -- First-launch guided setup (maintainer-ruled 2026-06-13) -------------- //
    // A ONE-TIME, stepped GUI to a working app. SLICE 1: shell + Language step +
    // Finish/start-collecting step; Encryption + sources-by-theme are placeholder
    // steps for the next slices. INVITATION LAYER for the network: the wizard
    // NEVER posts the network — "Go online & start collecting" goes through
    // ensureOnline, under THE consent popup's own disclosure on its last step. The one-time state is a
    // user-visible setting (Settings → General) + a localStorage flag, never hidden.
    // Zero-network on load by construction: it only reads localStorage and reuses
    // the in-memory LANGS_12 list (no fetch).
    const _GUIDE_KEY = "oo_guide_v1";
    // The visible step order. The encryption choice is made in the DB-unlock/install
    // flow (not a wizard placeholder) and sources auto-seed on boot, so those inert
    // "Coming soon" steps were removed (maintainer 2026-06-18). The first-launch flow
    // chooses the language FIRST (unlock.html, #420) and a permanent top-bar switcher
    // (invariant #15) always changes it, so the wizard's language step is redundant
    // (§2.5, autonomous 2026-06-21) — dropped; the #guide-wizard lang DOM + _gwRenderLangs
    // stay unreachable (the Desk lesson). S4.7: the real SOURCES-BY-THEME step is now
    // slotted before Finish (theme picker + language emphasis; loopback reads/writes only,
    // never external egress — the finish step's consented go-online is the only network path).
    // S05-09 S4 (Q1121 = a): the interface-depth question opens the guide. Standard is
    // pre-selected, so closing or skipping the guide leaves Standard; Essentials only by
    // a real choice. The guide only ever opens on an EMPTY corpus (checkEmptyCorpus), so
    // an existing install is never asked and stays at Full.
    const _GW_STEPS = ["depth", "sources", "finish"];
    let _gwIdx = 0;
    function _guideState() {
      try { return JSON.parse(localStorage.getItem(_GUIDE_KEY)) || {}; } catch { return {}; }
    }
    function _guideSave(s) {
      try { localStorage.setItem(_GUIDE_KEY, JSON.stringify(s)); } catch { /* private mode */ }
    }
    function guideDone() { return !!_guideState().done; }
    function _gwT(s) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s; }
    function _gwRenderLangs() {
      const box = $("gw-langs"); if (!box) return;
      const cur = (window.OOI18N && OOI18N.current()) || "en";
      // Native name = the identifier (invariant #15); flag is a visual cue only.
      box.innerHTML = LANGS_12.map(([code, flag, native]) =>
        `<button type="button" class="gw-lang" role="option" data-lang="${code}"
                 aria-selected="${code === cur ? "true" : "false"}">
           <span aria-hidden="true">${flag}</span>
           <span class="gw-native">${esc(native)}</span>
           ${code === cur ? '<span aria-hidden="true">✓</span>' : ""}</button>`).join("");
      box.querySelectorAll(".gw-lang").forEach(b => {
        b.onclick = async () => {
          await pickLang(b.dataset.lang);   // switches the WHOLE UI via THE i18n engine
          _gwRenderLangs();                 // repaint the selection + dir-aware layout
        };
      });
    }
    function _gwRenderDots() {
      const dots = $("gw-dots"); if (!dots) return;
      dots.innerHTML = _GW_STEPS.map((_, i) =>
        `<span class="gw-dot${i < _gwIdx ? " on" : ""}${i === _gwIdx ? " cur" : ""}" role="listitem"></span>`).join("");
    }
    function _gwPaint() {
      const step = _GW_STEPS[_gwIdx];
      document.querySelectorAll("#guide-wizard .gw-step").forEach(s =>
        s.hidden = s.dataset.step !== step);
      _gwRenderDots();
      // Step indicator "Step X / Y" — number-substituted at runtime so the keyed
      // template string ("Step") stays translatable (no ${} baked into the key).
      const prog = $("gw-progress");
      if (prog) prog.textContent = _gwT("Step") + " " + (_gwIdx + 1) + " / " + _GW_STEPS.length;
      const back = $("gw-back"), next = $("gw-next"), fin = $("gw-finish");
      const last = _gwIdx === _GW_STEPS.length - 1;
      if (back) back.disabled = _gwIdx === 0;
      // On the final step, Next/Finish hide — the step itself carries the
      // explicit "Go online & start collecting" / "Stay offline" choice, so the
      // generic Finish never implies a network action by itself.
      if (next) next.hidden = last;
      if (fin) fin.hidden = !last;
      if (step === "lang") _gwRenderLangs();
      if (step === "depth") _gwRenderDepth();
      if (step === "sources") _gwRenderSources();
      if (step === "finish") _gwRenderFinish();
    }
    // The finish step shows THE consent popup's own disclosure (_netDisclose: every lane and its hosts, the transport, the
    // local addresses, both caveats), drawn into this step, and "Go online" waits for it as the popup's button does. It used
    // to draw a shorter one of its own, without the lanes, so the first consent a reader gave was the least informed.
    // Reads only (loopback), so it is safe before the reader has decided anything.
    // The popup keeps the disclosure while it is open (a late read or a slow save must never take the list out from under its
    // live "Go online"); _wireGuide draws it here again when the popup closes.
    function _gwRenderFinish() {
      const dlg = $("guide-wizard"), pop = $("net-consent");
      if (!dlg || !dlg.open || _GW_STEPS[_gwIdx] !== "finish" || (pop && pop.open)) return Promise.resolve();
      return _netDisclose($("gw-disclosure"), $("gw-go-online"), { open: () => dlg.open });
    }
    // S4.7 sources-by-theme step. Real catalog tag taxonomy from the app's OWN loopback
    // /api/scheduler/coverage; the config is applied via a loopback PUT /config on leaving
    // the step. NEVER external egress (the app runs on loopback; the finish step's consented
    // go-online is the only path to the network). Themes default to ALL selected = collect
    // everything (the cover-everything ruling); a partial pick sets select_tags (a filter —
    // the user's explicit, reversible focus). Language emphasis -> language_equilibrium (a
    // cadence lever that ORDERS, never excludes).
    const _gwSrc = { picked: null, emph: {} };
    async function _gwRenderSources() {
      const box = $("gw-themes"); if (!box) return;
      let cov = null, cfg = null;
      try { cov = await api("/api/scheduler/coverage"); } catch (_e) { cov = null; }
      try { cfg = await api("/api/scheduler/config"); } catch (_e) { cfg = null; }
      const curTags = (cfg && cfg.select_tags) || [];
      const curEmph = (cfg && cfg.language_equilibrium) || {};
      const covTags = (cov && cov.tags) || [];
      const byTotal = {}; covTags.forEach((x) => { byTotal[x.tag] = x.total || 0; });
      // A `via:<origin>` tag records WHICH LIST a source came from (src/catalog/
      // provenance_scope.py), not what it writes about, so it is no theme: "via:curated" was
      // the first "theme" a new reader was offered. The seed plan drops them from its theme
      // view for the same reason (src/ingest/seed_plan.py). One exception: a via: tag an
      // earlier config ALREADY filters on is shown, checked, like any other pick, so the
      // filter stays visible and the reader can untick it; it is never kept out of sight.
      let tags = covTags.map((x) => x.tag).filter((x) => x && x !== "(untagged)"
        && (x.indexOf("via:") !== 0 || curTags.indexOf(x) >= 0));
      tags.sort((a, b) => (byTotal[b] || 0) - (byTotal[a] || 0));   // top themes by source count
      // The top 16, plus every tag the config already filters on even if it ranks lower: a
      // chosen tag that is not drawn is missing from the picks and would be dropped on save.
      tags = tags.slice(0, 16).concat(tags.slice(16).filter((x) => curTags.indexOf(x) >= 0));
      if (!tags.length) {
        box.innerHTML = `<div class="muted">${esc(_gwT("Themes will appear once your sources are set up. Your app collects from every source by default."))}</div>`;
      } else {
        if (_gwSrc.picked === null) {   // first open: default all-checked, unless a prior config narrowed it
          _gwSrc.picked = {};
          tags.forEach((tg) => { _gwSrc.picked[tg] = curTags.length ? curTags.indexOf(tg) >= 0 : true; });
        }
        // A source TAG is data, so it renders verbatim: `data-i18n-dyn` keeps the DOM
        // walker from translating the one tag that happens to equal a chrome key
        // ("technology" became "technologie" among fifteen English tags). The count goes
        // through fmtNum like every other count in the app (2026-09-27 re-walk U-11).
        const _n = (x) => (typeof fmtNum === "function") ? fmtNum(x || 0, 0) : String(x || 0);
        box.innerHTML = tags.map((tg) =>
          `<label class="gw-theme" style="display:inline-flex;align-items:center;gap:5px;border:1px solid var(--line);border-radius:8px;padding:4px 9px;cursor:pointer">`
          + `<input type="checkbox" data-theme="${esc(tg)}"${_gwSrc.picked[tg] ? " checked" : ""}> `
          + `<span data-i18n-dyn dir="auto">${esc(tg)}</span> <span class="muted">${_n(byTotal[tg])}</span></label>`).join("");
        box.querySelectorAll("input[data-theme]").forEach((cb) => {
          cb.onchange = () => { _gwSrc.picked[cb.dataset.theme] = cb.checked; _gwUpdateThemeNote(); };
        });
      }
      const emphBox = $("gw-emph-langs");
      if (emphBox) {
        if (!Object.keys(_gwSrc.emph).length) { for (const k in curEmph) _gwSrc.emph[k] = true; }
        emphBox.innerHTML = LANGS_12.map(([code, flag, native]) =>
          `<button type="button" class="gw-lang" data-emph="${code}" aria-pressed="${_gwSrc.emph[code] ? "true" : "false"}">`
          + `<span aria-hidden="true">${flag}</span> <span class="gw-native">${esc(native)}</span></button>`).join("");
        emphBox.querySelectorAll("[data-emph]").forEach((b) => {
          b.onclick = () => {
            const c = b.dataset.emph; _gwSrc.emph[c] = !_gwSrc.emph[c];
            b.setAttribute("aria-pressed", _gwSrc.emph[c] ? "true" : "false");
          };
        });
      }
      // The Q701-note toggle, install half. Seeded from the persisted setting so the
      // box shows the shipped default (or a value a re-run of the guide already saved)
      // rather than whatever the markup's `checked` attribute happened to be.
      const trust = $("gw-trust-history");
      if (trust) {
        api("/api/settings").then((st) => {
          trust.checked = st.trust_backup_fetch_history !== false;
        }).catch(() => { /* unreadable: leave the shipped default, never a guess */ });
      }
      _gwUpdateThemeNote();
    }
    function _gwUpdateThemeNote() {
      const note = $("gw-theme-note"); if (!note || !_gwSrc.picked) return;
      const all = Object.keys(_gwSrc.picked), on = all.filter((k) => _gwSrc.picked[k]);
      note.textContent = (on.length === 0 || on.length === all.length)
        ? _gwT("Collecting from every source (all themes).")
        : _gwT("Focusing your first collection on the selected themes. You can widen it anytime in Settings → Collect.");
    }
    // Apply the picks as scheduler config (a LOOPBACK settings write — never egress, never
    // starts a collection). All-or-none themes => NO filter (collect everything). Best-effort:
    // a settings write must never block onboarding.
    async function _gwApplySourcePrefs() {
      if (!_gwSrc.picked) return;   // the step was never opened -> change nothing
      const all = Object.keys(_gwSrc.picked), on = all.filter((k) => _gwSrc.picked[k]);
      const select_tags = (on.length === 0 || on.length === all.length) ? [] : on;
      const language_equilibrium = {};
      for (const k in _gwSrc.emph) if (_gwSrc.emph[k]) language_equilibrium[k] = 1;
      try {
        await api("/api/scheduler/config",
          { method: "PUT", body: JSON.stringify({ select_tags: select_tags, language_equilibrium: language_equilibrium }) });
      } catch (_e) { /* best-effort local settings write; never block the guide */ }
      // The Q701-note answer. A SEPARATE store from the scheduler config because it is
      // a different kind of thing -- what a future RESTORE may adopt, not what this
      // install collects -- and a separate request so one failing write cannot take
      // the other down with it. Both are loopback: /api/settings is a local read-write
      // with no egress, so neither is ensureOnline-gated.
      const trust = $("gw-trust-history");
      if (trust) {
        try {
          await api("/api/settings",
            { method: "PUT", body: JSON.stringify({ trust_backup_fetch_history: !!trust.checked }) });
        } catch (_e) { /* best-effort local settings write; never block the guide */ }
      }
    }
    // Where the reader starts (R682, R710 = b): a first run shows both views with NOTHING
    // preselected, so simple mode is only ever the reader's own pick; a re-run starts from the
    // view in use. Applied on closing the guide, any way it closes; no pick changes nothing.
    function _gwRenderStart() {
      // "done" is cleared by the Settings re-run toggle, so the first run is told apart by whether
      // a start was ever picked. A peek at a full-view tool still counts as simple mode.
      const inSimple = !!(window.ooSimple && window.ooSimple.mode() !== "full");
      const want = inSimple ? "simple" : (_guideState().start ? "full" : null);
      document.querySelectorAll('#guide-wizard input[name="gw-start"]').forEach((i) => { i.checked = want !== null && i.value === want; });
    }
    function _gwApplyStart() {
      const pick = document.querySelector('#guide-wizard input[name="gw-start"]:checked');
      const s = window.ooSimple;
      if (!pick || !s) return;
      const st = _guideState(); st.start = pick.value; _guideSave(st);
      if (pick.value === "simple" && s.mode() !== "simple") s.enter();
      else if (pick.value === "full" && s.mode() !== "full") s.leave();
    }
    function _gwRenderDepth() {
      const stored = (typeof getUi === "function") ? getUi().depth : null;
      const want = ["essentials", "standard", "full"].includes(stored) ? stored : "standard";
      document.querySelectorAll('#guide-wizard input[name="gw-depth"]').forEach((i) => { i.checked = i.value === want; });
    }
    // Applied on leaving the step AND on any way of closing the guide, so a skipped
    // question still leaves the pre-selected Standard (Q1121) rather than no answer.
    function _gwApplyDepth() {
      const pick = document.querySelector('#guide-wizard input[name="gw-depth"]:checked');
      if (pick && typeof setDepth === "function") setDepth(pick.value);
    }
    function openGuide() {
      const dlg = $("guide-wizard"); if (!dlg) return;
      // Never on top of an open network question: the reader answers that first, then the guide opens.
      const pop = $("net-consent");
      if (pop && pop.open) { pop.addEventListener("close", () => openGuide(), { once: true }); return; }
      _gwIdx = 0; _gwRenderStart(); _gwPaint();   // the start choice is set once per opening, so Back keeps a pick
      if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
      else dlg.setAttribute("open", "");
      if (window.OOI18N && OOI18N.apply) OOI18N.apply(dlg);  // translate freshly-shown chrome
      // A modal focuses its first focusable control, which here is the ✕: its "Close" bubble
      // then opened over the guide's first line on every first run (lane N walk, 2026-11-13).
      // Focus goes to the "what this app does" lines instead (tabindex -1), so a screen reader
      // starts there and Tab then reaches the depth choice before Next.
      { const intro = dlg.querySelector(".gw-intro"); if (intro && typeof intro.focus === "function") intro.focus(); }
      // Product feedback 2026-07-17: the network-status poll that decides whether to
      // show the airplane-mode coachmark runs independently of (and typically resolves
      // before) this wizard opening, so the coach could already be showing when the
      // wizard's own finish step arrives with the SAME "go online" invitation. Hide it
      // NON-permanently (never sets the "dismissed forever" flag) -- the wizard covers
      // the teaching purpose for this session; a future session where the user is still
      // offline (and the one-time guide won't reopen) can still show it normally.
      if (typeof dismissNetCoach === "function") dismissNetCoach(false);
    }
    // Closing the wizard for good marks the one-time state done (the user-visible
    // Settings toggle can flip it back on for the next load). It NEVER touches the
    // network — that is the finish step's explicit, consented choice.
    function closeGuide(markDone) {
      const dlg = $("guide-wizard"); if (!dlg) return;
      _gwApplyDepth();
      if (markDone !== false) { const s = _guideState(); s.done = true; _guideSave(s); }
      try { dlg.close(); } catch { dlg.removeAttribute("open"); }
      _gwApplyStart();   // after the dialog closes, so the view swap never happens under a modal
      _syncRerunGuide();
    }
    // The Settings "Re-run the first-launch guide" toggle is the user-VISIBLE
    // one-time state (not a hidden flag): ticking it clears `done` so the guide
    // shows again next load; unticking marks it done. Checked == "will re-run".
    function setRerunGuide(on) {
      const s = _guideState(); s.done = !on; _guideSave(s);
    }
    function _syncRerunGuide() {
      const cb = $("set-rerun-guide"); if (cb) cb.checked = !guideDone();
    }
    (function _wireGuide() {
      const next = $("gw-next"), back = $("gw-back"), fin = $("gw-finish"),
            close = $("gw-close"), go = $("gw-go-online"), stay = $("gw-stay-offline");
      if (next) next.onclick = async () => {
        if (_GW_STEPS[_gwIdx] === "depth") _gwApplyDepth();                // apply on leaving the step
        if (_GW_STEPS[_gwIdx] === "sources") await _gwApplySourcePrefs();  // apply on leaving the step
        if (!$("guide-wizard").open) return;   // closed while the picks were being saved
        if (_gwIdx < _GW_STEPS.length - 1) { _gwIdx++; _gwPaint(); }
      };
      if (back) back.onclick = () => { if (_gwIdx > 0) { _gwIdx--; _gwPaint(); } };
      if (fin) fin.onclick = () => closeGuide(true);
      if (close) close.onclick = () => closeGuide(true);   // X also completes the one-time guide
      if (stay) stay.onclick = () => closeGuide(true);
      // One screen, one decision (product feedback 2026-07-17): this step carries the popup's own disclosure, so its button
      // is the consenting click and no second dialog opens on top of it. `shownIn` only NAMES the screen: ensureOnline checks
      // that the complete disclosure really is on it, and opens the popup when it is not. It stays the ONE function that ever
      // POSTs /api/system/network (invariant #14).
      if (go) go.onclick = async () => {
        const t = _gwT;
        go.disabled = true;
        // This click stands only while the list it was made beside is still up. "Stay offline", Esc or Back while something
        // slow is running takes it back for good: a list drawn again later (its number is a new one) needs a new click.
        const drawn = _netConsentGen;
        const still = () => $("guide-wizard").open && _GW_STEPS[_gwIdx] === "finish" && drawn === _netConsentGen;
        await _gwApplySourcePrefs();   // persist theme/emphasis picks before collecting (loopback, no egress)
        if (!still()) return;   // nothing is asked or sent
        const online = await ensureOnline(t("Go online & start collecting"), { shownIn: $("gw-disclosure"), still });
        if (!online) {
          if (still()) _gwRenderFinish();   // the request failed: draws the disclosure again and gives the button back
          return;   // let the user retry or choose "Stay offline" instead of closing on failure
        }
        if (typeof _flashNet === "function") _flashNet(true);
        // The first-run reader is told WHERE the first result will appear (lane N): the
        // collector starts by itself, so without this the guide closed on an empty Home
        // with nothing saying what to do next. No time is promised: it depends on the network.
        const startSimple = !!document.querySelector('#guide-wizard input[name="gw-start"][value="simple"]:checked');
        toast(startSimple
          ? t("Collecting now. The first articles appear in Read as they arrive, then in Today.")
          : t("Collecting now. The first articles appear in Feed as they arrive, then in Home and Explore."), "ok");
        // Once online the background collector runs continuously on its own (only
        // airplane mode stops it) — no manual seed/ingest step or progress card needed.
        closeGuide(true);
      };
      const dlg = $("guide-wizard");
      if (dlg) dlg.addEventListener("cancel", () => closeGuide(true));   // Esc completes it too
      const pop = $("net-consent");
      if (pop) pop.addEventListener("close", () => _gwRenderFinish());   // the popup had the disclosure: back to this step
    })();

    // Read the CONFIRMED backend network state and paint it. A named helper
    // (rather than inlined into toggleNetwork below) for two reasons: it is a
    // plain read, sharing nothing with the go-OFFLINE POST that follows it in
    // toggleNetwork, and keeping the two textually distinct preserves a
    // maintainer-pinned invariant test that locates "the offline POST" inside
    // toggleNetwork's body by searching for the one literal
    // `api("/api/system/network"` call there (test_airplane_toggle_gives_instant_feedback).
    async function _resolveNetState() {
      const nm = await api("/api/system/network", {ooNow: true});  // behind a click: oo-token.js keeps a connection free for it (row 1337)
      _paintNetwork(nm.online);   // also confirms _netStateKnown
      return nm.online;
    }

    // The first answer, asked for as soon as the page's language is ready (app-boot.js) instead of waiting for the poll behind
    // every other start-up request: until it lands the button carries the offline mark, which is wrong on a page reloaded
    // while the app is online. An answer that something else confirmed first is never painted over.
    async function _askFirstNetState() {
      try { const nm = await api("/api/system/network"); if (!_netStateKnown) _paintNetwork(nm.online); }
      catch (_e) { /* the poll asks again */ }
    }
    // Row 1495: the answer to an airplane press also waits for the collector's loop to end (up to 10 s, or more when it is stuck), while the switch itself was set
    // when the press arrived. So the state is asked for meanwhile, and `seen` is told once the app says it is offline. `asking()` ends the asking.
    async function _whenOffline(asking, seen) {
      while (true) {
        await new Promise((r) => setTimeout(r, 400));
        if (!asking()) return;
        let nm = null;
        try { nm = await api("/api/system/network", {ooNow: true}); } catch (_e) { /* asked again */ }
        if (!asking()) return;
        if (nm && !nm.online) { seen(nm.online); return; }
      }
    }

    async function toggleNetwork() {
      const btn = $("net-toggle");
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The `off` class is only ever a CONFIRMED state once _paintNetwork has run
      // (see _netStateKnown above) -- before that it is at best the boot-time
      // best-known-default paint. A click that lands before the first real
      // GET /api/system/network resolves (~5s, queued behind ~30 boot calls --
      // P0 audit §0c) used to trust that unconfirmed class outright: if it read
      // as "online-looking" the click silently took the "already offline,
      // no-op" branch, with no consent dialog and no feedback of any kind. So:
      // without a confirmed answer yet, resolve the truth now (loopback, cheap)
      // instead of guessing. Once a real answer has landed this is the same
      // instant classList read as before -- no behavior change for the normal case.
      let goingOnline;
      if (_netStateKnown) {
        goingOnline = btn.classList.contains("off");
      } else {
        try {
          goingOnline = !(await _resolveNetState());
        } catch (_e) {
          // Truly unreachable: fall back to the best-known class rather than
          // doing nothing at all -- still better than a silent no-op.
          goingOnline = btn.classList.contains("off");
        }
      }
      if (!goingOnline) {
        // GOING OFFLINE: react INSTANTLY. The POST that trips the kill switch + installs
        // the airplane socket guard can take a moment (esp. with an in-flight fetch), and
        // waiting on it before any feedback made the button feel laggy/broken. So the button
        // shows at once that it is ASKING, with a brief "Entering airplane mode" pop-up. It
        // shows OFF only once the app has answered that it is offline (row 1491): painted
        // before, a reader could close the page on a state nothing had confirmed.
        _paintNetAsking(1);
        let asking = true, flashed = false;
        const asked = () => { if (asking) { asking = false; _paintNetAsking(-1); } };
        const confirmed = (online) => {   // the app's own answer, whichever of the two comes first
          asked();
          _paintNetwork(online);
          if (!online && !flashed) { flashed = true; _flashNet(false); }
        };
        _airplanePopup(t("Entering airplane mode"));
        // Tentative until the POST that actually trips the kill switch resolves — don't
        // claim requests are refused BEFORE that is true (honesty by construction).
        toast(t("Going offline — cutting new network requests…"), "err");
        try {
          _whenOffline(() => asking, confirmed);
          const r = await api("/api/system/network", {method:"POST", body: JSON.stringify({online:false})});
          confirmed(r.online);
          // The stream stops with this POST: read the Wikipedia toggle again now that it has.
          if (typeof _wikiLaneRefreshSoon === "function") _wikiLaneRefreshSoon();
          if (!r.online && r.ai_install_still_running) toast(t("Offline for this app, but the AI install it started has not stopped yet: it may still be downloading. Check the task manager."), "err");
          else if (!r.online) toast(t("Offline — every new network request is refused. One in-flight request may finish."), "err");
        } catch (e) {
          asked();
          toast(e.message, "err");
          try { await _resolveNetState(); } catch (_e) { /* no answer: the button keeps the last state the app confirmed */ }
        }
        return;
      }
      // GOING ONLINE: EVERY transition is consented (maintainer-ruled). ensureOnline runs
      // the ONE consent popup + POSTs + repaints, so its dialog IS the immediate feedback.
      try {
        if (!await ensureOnline(t("Allow network requests again"))) return;
        _flashNet(true);
        toast(t("Back online — network requests allowed again."), "ok");
      } catch (e) { toast(e.message, "err"); }
    }
    // Row 1491: an airplane press of this browser that never got an answer (the page or the browser closed at that moment). Offline is the side that loses
    // nothing, so it is pressed again here, and said; not when the app went online well after it (a minute: nothing that was already under way), a deliberate press.
    async function repeatUnconfirmedOffline() {
      let at = 0;
      try { at = Number(localStorage.getItem("oo.net.offline-unconfirmed")) || 0; } catch (_e) { /* no storage: nothing was kept */ }
      if (!at) return;
      const wait = at + 5000 - Date.now();
      if (wait > 0 && wait <= 5000) { setTimeout(repeatUnconfirmedOffline, wait); return; }  // another tab may be waiting for that very answer
      try {
        const now = await api("/api/system/network");
        if (!now.online || (now.online_since && now.online_since * 1000 > at + 60000)) {
          localStorage.removeItem("oo.net.offline-unconfirmed");
          return;
        }
        const r = await api("/api/system/network", {method:"POST", body: JSON.stringify({online:false})});
        _paintNetwork(r.online);
        if (r.online) return;
        _flashNet(false);
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        toast(t("Your last airplane press was not confirmed, so the app is now offline."), "err");
      } catch (_e) { /* no answer again: the time stays, for the next load */ }
    }
    // AI-install egress-window state. Declared HERE, above _paintNetwork, because
    // that function reads _egressState for its third-state title; the rest of the
    // window's functions live further down beside ensureOnline.
    let _egressState = null;      // last status payload, or null
    let _egressTimer = 0;         // poll handle while a window is open
    let _egressBarHtml = "";      // last markup WRITTEN to the bar (aria-live: no-op when unchanged)
    // Direction-aware transition flash (§3): go-on = live accent, go-off = calm/grounded.
    function _flashNet(online) {
      let f = document.getElementById("net-flash");
      if (!f) { f = document.createElement("div"); f.id = "net-flash"; document.body.appendChild(f); }
      f.classList.remove("go-on", "go-off"); void f.offsetWidth;
      f.classList.add(online ? "go-on" : "go-off");
    }
    // A brief centered pop-up acknowledging airplane mode INSTANTLY (the backend
    // kill-switch + socket-guard install lags a moment). Auto-dismisses (~1.6 s), or
    // click the backdrop / OK to close now. Purely cosmetic, non-blocking feedback.
    function _airplanePopup(msg) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const old = document.getElementById("net-popup"); if (old) old.remove();
      const wrap = document.createElement("div");
      wrap.id = "net-popup"; wrap.className = "net-popup";
      wrap.innerHTML = `<div class="net-popup-card" role="status" aria-live="polite">`
        + `<div class="net-popup-glyph" aria-hidden="true">✈</div>`
        + `<div class="net-popup-msg">${esc(msg)}</div>`
        + `<button type="button" class="net-popup-ok" data-i18n-dyn></button></div>`;
      let tm = 0;
      const close = () => { clearTimeout(tm); wrap.remove(); };
      wrap.addEventListener("click", (e) => { if (e.target === wrap) close(); });  // click outside = close
      const ok = wrap.querySelector(".net-popup-ok");
      ooLive(ok, () => t("OK"));   // held (row 367)
      ok.addEventListener("click", close);
      document.body.appendChild(wrap);
      tm = setTimeout(close, 1600);
    }
    // A press to go offline that the app has not answered yet (row 1491): the plane keeps the last CONFIRMED state and a dashed ring says it is being asked.
    let _netAsking = 0, _netTitle = "";
    function _paintNetAsking(by) {
      _netAsking = Math.max(0, _netAsking + by);
      const btn = $("net-toggle"); if (!btn) return;
      btn.classList.toggle("asking", _netAsking > 0);
      btn.setAttribute("aria-busy", _netAsking > 0 ? "true" : "false");
      if (_netAsking > 0) {
        const said = ((window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s))("Going offline — cutting new network requests…");
        if (btn.title !== said) _netTitle = btn.title;
        btn.title = said;
      } else if (_netTitle) { btn.title = _netTitle; _netTitle = ""; }   // no answer came: what it said before stands
    }
    function _paintNetwork(online) {
      // From here on the button's state is a REAL, confirmed answer -- see
      // _netStateKnown's declaration above.
      _netStateKnown = true;
      // Remember the state so the activity chip can show "Collecting paused" when a
      // background pass is in flight but the kill switch is engaged (Item V).
      const _was = _netOnline;
      _netOnline = online;
      // The local LLM (Ollama) is refused under airplane mode, so its pill goes
      // stale offline at boot (we boot offline). Re-check it the moment we go online
      // so it reflects a now-reachable Ollama without the user opening Settings.
      if (online && _was !== true && typeof loadLlmHealth === "function") loadLlmHealth();
      // The Wikipedia toggle reads the status, and going online (or offline) is what
      // starts (or stops) the stream: repaint it at the crossing rather than up to a
      // minute later, or it keeps saying "chosen, not connected" over a live stream. A
      // second read follows, because a stream takes a moment to connect.
      // Its own memory of the last PAINT, not ``_was``: ``_netOnline`` is also written by the
      // activity poll without a paint, which could swallow the crossing, and it starts at
      // true, which would count the first paint at boot as one.
      if (_wikiNetSeen !== null && _wikiNetSeen !== online && typeof _wikiLaneRefreshSoon === "function") {
        _wikiLaneRefreshSoon();
      }
      _wikiNetSeen = online;
      _paintActivity();
      const btn = $("net-toggle"); if (!btn) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Airplane-mode semantics (maintainer-ruled): ONE constant glyph whose
      // FILL is the state — filled = offline engaged. Never an action glyph.
      const plane = document.getElementById("net-plane");
      if (plane) plane.setAttribute("fill", online ? "none" : "currentColor");
      const label = document.getElementById("net-label");
      if (label) label.textContent = online ? t("Online") : t("Offline");
      // State-specific hover title (field test 2026-06-19 #5): name the ACTION the
      // click performs. The button is data-i18n-dyn so the i18n observer won't revert
      // this; the oo:langchange listener re-calls _paintNetwork to re-translate it.
      // THIRD STATE. With an AI-install egress window open the plain offline
      // title -- "every new network request will be refused" -- is simply FALSE,
      // and a hover that lies about the operator's own exposure is exactly the
      // fabricated assurance this project forbids. The plane's FILL still means
      // the kill switch (invariant #14, untouched); only the words change.
      // R1050: an install still downloading past the window's deadline keeps this third state: never shown fully offline.
      const _egressOpen = !!(_egressState && (_egressState.open || _egressState.past_deadline));
      btn.title = online
        ? t("Online — click to go offline (airplane mode); every new network request will be refused.")
        : _egressOpen
          ? t("Offline (airplane mode), except the AI install you allowed — collection stays stopped. Click to go fully online.")
          : t("Offline (airplane mode) — click to go online; you'll be asked to confirm first.");
      if (_netAsking > 0) _paintNetAsking(0);   // a paint in the meantime (a poll, a language switch) keeps saying it is being asked
      btn.classList.toggle("off", !online);
      btn.classList.toggle("egress-open", !online && _egressOpen);
      document.body.classList.toggle("net-offline", !online);
      // Onboarding coachmark: invite once when we first learn we're offline;
      // retire it for good once the user is online (they've learned the switch).
      // An open window must NOT retire it (the operator has not gone online in the
      // sense the coach teaches) and must not trigger it either (inviting someone
      // to "go online" while a window is already open just muddles the two).
      if (online) { _coachChecked = true; dismissNetCoach(true); }
      else if (!_coachChecked && !_egressOpen) { _coachChecked = true; maybeShowNetCoach(); }
    }
    // -- Airplane-mode onboarding coachmark (maintainer-ruled 2026-06-13) ------
    // Teaches the ONE online/offline switch. INVITATION LAYER ONLY: the "Go
    // online" action routes through toggleNetwork() -> ensureOnline, so the ONE
    // consent popup still fires; the coach NEVER calls the network API itself.
    // Dismissal is remembered locally; prominent on first launches, then subtle,
    // and never naggy (capped, and retired once the user goes online).
    const _COACH_KEY = "oo_net_coach_v1";
    let _coachChecked = false;
    function _coachState() {
      try { return JSON.parse(localStorage.getItem(_COACH_KEY)) || {}; } catch { return {}; }
    }
    function _coachSave(s) {
      try { localStorage.setItem(_COACH_KEY, JSON.stringify(s)); } catch { /* private mode */ }
    }
    // THE COACH IS A STRIP IN THE CHROME, IN FLOW (2026-09-27 re-walk O-1), so only its
    // ARROW is placed here. History, because each step fixed the last one's victim: a
    // floating bubble beside the plane landed in the top bar's own row (in Arabic every
    // time, over #tm-open, #rate-toggle, #wiki-toggle and #llm); below the top-bar
    // buttons it sat on the facet-subtab strip `.chrome` relocates there; below the
    // whole chrome it sat where every tab page begins -- on the heading and the
    // visible-by-default caveat (#living-caveat), and once scrolled on a form input
    // (#sch-pages). A position:fixed box has no free rectangle to go to, because the
    // page fills the viewport. In flow under the top bar it covers nothing by
    // construction, in either reading direction and at any width, and the arrow still
    // points at the plane: its centre is put under the plane's centre, clamped inside
    // the strip. The strip spans the main column, so the clamp only bites on a plane
    // near a corner.
    let _coachRO = null;
    function _placeCoach() {
      const el = $("net-coach"), btn = $("net-toggle");
      if (!el || !btn || !el.classList.contains("show")) return;
      const arrow = el.querySelector(".coach-arrow");
      if (!arrow) return;
      const b = btn.getBoundingClientRect(), c = el.getBoundingClientRect();
      const half = 5.5;   // half the arrow's 11 px box
      // `left` is measured from the padding box, inside the left border (3 px of accent
      // in LTR, where border-inline-start is the left one; 1 px in RTL): clientLeft.
      const x = b.left + b.width / 2 - c.left - (el.clientLeft || 0) - half;
      const inner = el.clientWidth || c.width;
      arrow.style.left = Math.max(8, Math.min(x, inner - 2 * half - 8)) + "px";
    }
    function dismissNetCoach(permanent) {
      const el = $("net-coach"); if (el) el.classList.remove("show", "prominent");
      if (permanent) { const s = _coachState(); s.dismissed = true; _coachSave(s); }
      window.removeEventListener("resize", _placeCoach);
      if (_coachRO) _coachRO.disconnect();
    }
    function maybeShowNetCoach() {
      const el = $("net-coach"), btn = $("net-toggle"); if (!el || !btn) return;
      const offline = document.body.classList.contains("net-offline") || btn.classList.contains("off");
      if (!offline) return;                              // only invite when actually offline
      // Product feedback 2026-07-17: on a first-run install the guide wizard's OWN
      // finish step already invites "Go online & start collecting" -- showing this
      // bubble AT THE SAME TIME pointed two separate prompts at the same decision.
      // The wizard covers the same teaching purpose for a first-run user, so skip
      // the coach while it's open (openGuide() also hides it non-permanently if it
      // was already showing, for the reverse ordering).
      const wiz = $("guide-wizard");
      if (wiz && wiz.open) return;
      // The same for the first-run Wikipedia wizard, which now opens BEFORE the guide
      // (U8): shown behind that modal the coach is a prompt nobody can press, and the
      // guide that follows it hides the coach anyway.
      if (typeof wikiWizardPending === "function" && wikiWizardPending()) return;
      const s = _coachState();
      if (s.dismissed || (s.seen || 0) >= 6) return;     // respected + never naggy
      s.seen = (s.seen || 0) + 1; _coachSave(s);
      const go = $("net-coach-go"), no = $("net-coach-dismiss");
      if (go) go.onclick = () => { dismissNetCoach(true); toggleNetwork(); };  // consent still fires
      if (no) no.onclick = () => dismissNetCoach(true);
      el.classList.add("show");
      el.classList.toggle("prominent", s.seen <= 2);     // prominent first launches, subtle after
      _placeCoach();
      setTimeout(_placeCoach, 220);                      // reposition after i18n reflow
      window.addEventListener("resize", _placeCoach);
      // The chrome changes height WITHOUT a window resize: a tab with facet subtabs
      // relocates its strip under the top bar, and a language switch re-wraps both.
      // Re-place on those too (a direction flip is re-placed from app-boot.js's
      // oo:langchange listener, since it moves the plane without resizing anything).
      const chrome = btn.closest(".chrome");
      if (chrome && typeof ResizeObserver === "function") {
        if (!_coachRO) _coachRO = new ResizeObserver(() => _placeCoach());
        _coachRO.observe(chrome);
      }
    }
    // ONE consent design for every offline->online transition: what will
    // happen + the machine's LOCAL addresses (kernel tables; fetching a
    // public-IP echo pre-consent would itself be a network call, so we never
    // do it — the popup says what the public IP is instead).
    //
    // opts.shownIn: for a caller whose OWN screen carries the disclosure (today only the first-launch guide's last step): the
    // element that holds it. The popup is skipped only when _netDisclosureShown finds the complete disclosure visible there,
    // so a caller that names a screen without it still gets the popup. This function REMAINS the only one that ever POSTs
    // /api/system/network.
    // The single POST that ever flips the network online — shared by the dialog's
    // "ok" button AND a shownIn caller, so there is exactly ONE place in the app
    // that performs this request (never duplicated inline per-caller).
    async function _postGoOnline() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const r = await api("/api/system/network", {method:"POST", body: JSON.stringify({online:true})});
        _paintNetwork(r.online);
        // The endpoint re-READS the kill switch rather than echoing the request (it is
        // honest about the state it actually reached), so a 200 can still carry
        // online:false. That path used to return quietly: the button repainted to
        // airplane and the operator was told nothing -- the silent half of the field
        // report "sometimes the app remains in airplane mode with no explanation"
        // (2026-08-02). A refusal must be as loud as a failure.
        if (!r.online) {
          toast(t("Still offline — the request was accepted but airplane mode is still on. Try again."), "err");
        }
        return r.online === true;   // only a real true counts as online (R822)
      } catch (e) { toast(e.message, "err"); return false; }
    }
    // ---- the consent popup's per-lane host disclosure (Q1001 + Q1002) ------
    // The operator makes ONE decision here (invariant #14: one popup, one
    // ensureOnline), so this is where they are told what that decision reaches.
    // The hosts come from window.OO_NET_LANES -- the SAME table
    // docs/SECURITY.md is pinned against by
    // tests/test_security_endpoint_enumeration.py, so the popup and the security
    // notes cannot say different things.
    //
    // WHAT GOES WHERE. The BODY names the lanes, because "which of these is on"
    // is the decision; the HOVER carries each lane's hosts, because fourteen host
    // lists would bury the decision. That is layering (invariant #17), not
    // hiding: the two hints below the list -- the public-address one and the
    // "this is not a hardware switch" one -- stay visible, as the
    // informed-consent non-negotiable requires.
    //
    // ABSENT IS NOT OFF. If a settings read fails, the lane says so in words
    // rather than rendering as off: "we could not check" and "it is off" are
    // opposite answers to someone deciding whether to go online.
    const _NET_STATE_ON = "on", _NET_STATE_OFF = "off",
          _NET_STATE_ASK = "ask", _NET_STATE_UNKNOWN = "unknown";

    // `enabling` names the lane the action being consented to turns ON (the Wikipedia
    // toggle's Start). The popup describes the state the operator is agreeing to, so
    // that lane is sorted as switched on -- never under "Switched off right now", which
    // is the very state the click is about to end (delegated click-through, row P).
    //
    // `whenOn: "ask"` is a lane whose switch only PERMITS a request the operator then
    // makes by hand (Discover by topic): switched on it is "only when you ask for it",
    // never "runs on every collection pass" -- docs/SECURITY.md's row says it is never
    // part of the scheduler, and the popup must say the same thing (row H).
    function _laneState(lane, cfg, enabling) {
      if (lane.trigger === "pass") return _NET_STATE_ON;
      if (lane.trigger === "click") return _NET_STATE_ASK;
      if (lane.noOptOut && lane.trigger === "ride-along") return _NET_STATE_ON;
      const on = lane.whenOn === "ask" ? _NET_STATE_ASK : _NET_STATE_ON;
      if (enabling && lane.id === enabling) return on;
      const src = cfg[lane.settingFrom];
      if (!lane.setting || src === undefined) return _NET_STATE_ON;
      if (src === null) return _NET_STATE_UNKNOWN;           // the read failed
      // A lane reached by SEVERAL switches (net-hosts.js: `setting` as an array) is on
      // while ANY of them is on, unknown while one is unreadable and none is on, and
      // off only when every one reads off. "Off" here tells the operator no request
      // will go to these hosts, so one switch being off must never be enough to say it.
      const states = [].concat(lane.setting).map((key) => {
        const v = src[key];
        if (v === undefined || v === null) return _NET_STATE_UNKNOWN;
        if (lane.settingOn !== undefined) {
          return v === lane.settingOn ? _NET_STATE_ON : _NET_STATE_OFF;
        }
        if (typeof v === "number") return v > 0 ? _NET_STATE_ON : _NET_STATE_OFF;
        return v ? _NET_STATE_ON : _NET_STATE_OFF;
      });
      if (states.includes(_NET_STATE_ON)) return on;
      if (states.includes(_NET_STATE_UNKNOWN)) return _NET_STATE_UNKNOWN;
      return _NET_STATE_OFF;
    }

    // HOW A FETCH LEAVES, as one of five tokens (S04-08's S5, Q1014: "each lane
    // declares its transport in the consent hover"). `kind` is the SERVER's reading of
    // the fetch path (src/safety/fetcher.py:transport_summary), never re-derived here
    // from the stored fields: this popup used to read `http_proxy` alone, so it said
    // "fetches ride the proxy you configured" in transparent mode, where that proxy is
    // not used; "no proxy" beside a working pool; and "no proxy" when the settings
    // could not be read at all. Anything but the four known kinds is "unknown".
    function _transportKind(cfg) {
      const tr = cfg && cfg.safety && cfg.safety.transport;
      const k = tr && tr.kind;
      return (k === "direct" || k === "proxy" || k === "pool" || k === "refused") ? k : "unknown";
    }

    // Row 250 (R766): the stored choice could not be read, yet the environment names a
    // proxy, so the transport above is real but nobody CHOSE protected mode. The server
    // marks it (transport_summary's "stored"); the popup then never says "protected mode is on".
    function _storeUnreadable(cfg) {
      const tr = cfg && cfg.safety && cfg.safety.transport;
      // Also the other unreadable state: no environment proxy, so the server could not name a
      // transport at all (transport_summary's {kind: "unknown", reason: "unreadable"}).
      return !!(tr && (tr.stored === "unreadable" || (tr.kind === "unknown" && tr.reason === "unreadable")));
    }

    // One lane's transport line. A lane that does not use the ethical fetcher leaves on
    // its own connection whatever the mode, so its line depends on the mode only in
    // how loudly it says so: with protected mode on, "direct" is the fact an operator
    // relying on Tor most needs to see before going online.
    function _laneTransport(lane, kind, unreadable) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const protectedMode = kind === "proxy" || kind === "pool" || kind === "refused";
      if (lane.fetcher === false) {
        // A MIXED lane says so in every mode, not only with protected mode on: its
        // installer check IS a guarded fetch (docs/SECURITY.md's "Mixed." row), so
        // the plain "not through the fetcher" line would deny a path it takes (row H).
        // Row 250: with the settings unreadable and no environment proxy, the install and the
        // update are refused (R766) and so is every check the fetcher would make (R117): a mixed
        // lane must not read as "mostly direct".
        if (unreadable && kind === "unknown" && lane.mixed) return t("Transport: none — the settings could not be read, so these fetches are refused, never sent direct.");
        if (!protectedMode) {
          if (lane.mixed && lane.id === "update") return t("Mostly not through this app's fetcher or proxy — only the update check uses the fetcher.");
          return lane.mixed
            ? t("Mostly not through this app's fetcher or proxy — only the installer check uses the fetcher.")
            : t("Not through this app's fetcher or proxy.");
        }
        // Row 250 (R766): settings that could not be read are treated as protected mode, but
        // nobody chose it, so these lines never say "protected mode is on". The install and the
        // update themselves are refused outright then (R766), so a mixed lane says that.
        if (unreadable) {
          if (lane.mixed && kind !== "refused") return t("Transport: the install or update itself is refused while the settings cannot be read; any check that runs goes through the proxy named in this computer's environment.");
          if (lane.mixed) return t("Transport: none — the settings could not be read, so these fetches are refused, never sent direct.");
          return t("Transport: direct, even though the unreadable settings are treated as protected mode — this lane does not use a proxy, so these hosts see your address.");
        }
        // With no usable proxy the installer check is refused, not proxied, so the
        // "mostly direct" line would overclaim; the plain direct line is the true one.
        if (lane.mixed && lane.id === "update" && kind !== "refused") {
          return t("Transport: mostly direct, even with protected mode on — only the update check goes through your proxy; the git download does not, so GitHub sees your address.");
        }
        return (lane.mixed && kind !== "refused")
          ? t("Transport: mostly direct, even with protected mode on — only the installer check goes through your proxy, so the download hosts see your address.")
          : t("Transport: direct, even with protected mode on — this lane does not use your proxy, so these hosts see your address.");
      }
      if (kind === "direct") return t("Transport: direct — protected mode is off, so these hosts see your address.");
      if (kind === "proxy") return t("Transport: through your proxy.");
      if (kind === "pool") return t("Transport: through your proxy pool, one member per host.");
      if ((kind === "refused" || kind === "unknown") && unreadable) return t("Transport: none — the settings could not be read, so these fetches are refused, never sent direct.");
      if (kind === "refused") return t("Transport: none — protected mode is on with no usable proxy, so these fetches are refused, never sent direct.");
      return t("Transport: unknown — the safety settings could not be read.");
    }

    // The line under the list, for the lanes that DO use the fetcher.
    function _transportHint(kind, unreadable) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (unreadable && (kind === "proxy" || kind === "pool")) return t("The settings could not be read, so protected mode is assumed: fetches ride the proxy named in this computer's environment, and a lane never falls back to the clear internet on its own.");
      if (unreadable && kind === "unknown") return t("The settings could not be read and no proxy is named in this computer's environment, so fetches are refused rather than sent direct.");
      if (unreadable && kind === "refused") return t("The settings could not be read, so fetches are refused as if protected mode were on: the proxy named in this computer's environment cannot be used.");
      if (kind === "proxy") return t("Fetches ride the proxy you configured; a lane never falls back to the clear internet on its own.");
      if (kind === "pool") return t("Fetches ride your proxy pool, one member per host; a lane never falls back to the clear internet on its own.");
      if (kind === "refused") return t("Protected mode is on but no usable proxy is set, so fetches are refused rather than sent direct.");
      if (kind === "direct") return t("Protected mode is off, so fetches go direct — the hosts above see your address.");
      return t("Could not read how fetches leave this machine, so this cannot say whether they use a proxy.");
    }

    // What the lane reaches, as ONE translated sentence for the #oo-tip bubble.
    // Host names are literal tokens and stay verbatim; every word around them is
    // translated, because a hover is a caveat surface and this project's caveats
    // ship in twelve locales.
    function _laneHostTitle(lane, kind, unreadable) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const parts = [];
      // Each host sits in a left-to-right ISOLATE (U+2066 … U+2069). The bubble is
      // plain text in an RTL document under Arabic, so without it the bidi algorithm
      // moved the "*." of "*.wikipedia.org" to the far end of the line (row H). The
      // isolates are invisible and change no host's spelling.
      if (lane.hosts && lane.hosts.length) {
        parts.push(lane.hosts.map((h) => "⁦" + h + "⁩").join(" · "));
      }
      if (lane.hostsFrom) {
        parts.push(String(lane.hostCount) + " " + t("hosts") + " — " +
                   t("the full list is in the security notes"));
      }
      if (!parts.length) parts.push(t("a host you name yourself — nothing is bundled"));
      // R761 (row 224): a search lane also reaches every site the search RETURNS, which no
      // table can name in advance. Say so, and name each feed address probed on each of
      // them: `probePaths` is FEED_PROBE_PATHS exactly (a test ties the two).
      if (lane.resultSites) {
        parts.push(tf("then each site the search returns: its robots.txt, its page, the feed links it names (which may sit on another site), and these feed addresses on it: {paths}. Any of these addresses that redirects leads to another site too, whose robots.txt is read first.",
                      { paths: (lane.probePaths || []).map((p) => "⁦" + p + "⁩").join(" · ") }));
      }
      // R773 (3), row 249: a candidate discovery found is then JUDGED, and the trial reaches the candidate's own
      // site only. `trialFeedLinks` is TRIAL_FEED_LINKS_MAX and `sitemapPaths` the conventional sitemap
      // addresses, exactly (tests/test_qualification_trial_disclosure_r773.py ties the three).
      if (lane.candidateTrial) {
        parts.push(tf("then, to judge each candidate it found, on that candidate's own site only: its robots.txt, its home page, at most {n} feed links that page names, a few articles those feeds list, and otherwise its sitemap (the one its robots.txt names, or {paths}) and a few articles it lists. No link to another site is followed, but an article or feed address that redirects can lead to another site, whose robots.txt is read first.",
                      { n: String(lane.trialFeedLinks), paths: (lane.sitemapPaths || []).map((p) => "⁦" + p + "⁩").join(" · ") }));
      }
      parts.push(_laneTransport(lane, kind, unreadable));
      // A STEP, not only a host: part of this lane is programs the app starts, and the
      // installer script's own download of Ollama is one of them (net-hosts.js `spawned`).
      if (lane.spawned) {
        parts.push(t("Part of this lane is programs the app starts — pip, the Hugging Face downloader and Ollama's own install script, which downloads the Ollama program from ollama.com (and, for an NVIDIA GPU with no driver, the driver from NVIDIA's and your system's package servers). The app cannot limit where these programs connect."));
      }
      if (lane.noOptOut) {
        parts.push(t("Always on: the code reads a switch that does not exist yet, so this cannot be turned off today."));
      }
      if (lane.settingUnreachable) {
        parts.push(t("Its off-switch exists but the app cannot reach it: the settings endpoint accepts the change and discards it."));
      }
      return parts.join(" — ");
    }

    function _laneLine(lane, kind, unreadable) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const n = (lane.hosts && lane.hosts.length) || lane.hostCount || 0;
      // "n=" rather than "N hosts": the house convention for a count (invariant
      // #16), and it sidesteps a plural this app has no framework for -- the
      // sibling `${n} ${t("sources")}` sites all render "1 sources" today. The
      // hover spells the number out in words, where the only lanes that reach it
      // are the two classes, whose counts are never 1.
      const count = (n ? ` <span class="muted">n=${n}</span>` : "") +
        // R761: visible on the row, not only in the hover -- the sites a search returns are
        // contacted too, and the operator should see that before the click that goes online.
        (lane.resultSites ? ` <span class="muted">${esc(t("+ each site the search returns"))}</span>` : "");
      // tabindex="0": the hosts live in the hover, and invariant #17 opens the bubble on
      // hover, KEYBOARD FOCUS or long-press. A plain span never takes focus, so Tab
      // skipped every lane and a keyboard user could not read one host (row H).
      return `<div><span tabindex="0" title="${esc(_laneHostTitle(lane, kind, unreadable))}">${esc(t(lane.label))}</span>${count}</div>`;
    }

    function _renderNetLanes(cfg, enabling) {
      const box = document.getElementById("net-consent-lanes");
      if (!box) return;
      // Held (row 367): the disclosure is drawn again in the new language if it changes while the popup is open,
      // from the same settings it was drawn from; a late answer (onLate) re-takes it with the newer ones.
      ooLiveHtml(box, () => {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
        const lanes = window.OO_NET_LANES || [];
        // never a silent empty box
        if (!lanes.length) return `<div class="muted">${esc(t("The host table could not be read."))}</div>`;
        const by = {on: [], ask: [], off: [], unknown: []};
        lanes.forEach((l) => by[_laneState(l, cfg, enabling)].push(l));
        const kind = _transportKind(cfg);
        const unreadable = _storeUnreadable(cfg);
        const line = (l) => _laneLine(l, kind, unreadable);
        const out = [];
        if (by.on.length) {
          out.push(`<div class="muted" style="margin-top:2px">${esc(t("Runs on every collection pass:"))}</div>`);
          out.push(by.on.map(line).join(""));
        }
        if (by.ask.length) {
          out.push(`<div class="muted" style="margin-top:6px">${esc(t("Only when you ask for it:"))}</div>`);
          out.push(by.ask.map(line).join(""));
        }
        if (by.off.length) {
          out.push(`<div class="muted" style="margin-top:6px">${esc(t("Switched off right now:"))}</div>`);
          out.push(by.off.map(line).join(""));
        }
        if (by.unknown.length) {
          out.push(`<div class="muted" style="margin-top:6px">${esc(t("Could not read whether these are on:"))}</div>`);
          out.push(by.unknown.map(line).join(""));
        }
        out.push(`<div class="hint" style="margin-top:6px">` + esc(_transportHint(kind, unreadable)) + `</div>`);
        return out.join("");
      });
      // No marking call is needed: app-boot.js's MutationObserver adds
      // .oo-tip-target to every [title] that enters the DOM, which is exactly
      // what invariant #17 means by "the convention cannot be forgotten".
    }

    // Three loopback reads, in parallel, each degrading to null -- which renders
    // as "could not read", never as "off". They egress nothing, so they are not
    // themselves gated (invariant #14e is about calls that LEAVE the machine).
    //
    // BOUNDED, and the popup's "Go online" waits for the answer (2026-09-27 re-walk
    // M-14). This used to be a bare Promise.all: the lanes rendered only after the
    // SLOWEST read, while the button was live from the first frame. Under a running
    // fold /api/custody/settings took 5.7 s, so for that long the popup read "…"
    // where it says that consenting starts collection -- consent clickable, the
    // disclosure missing. Now a read that has not answered by _NET_CONSENT_READ_MS
    // counts as unreadable ("could not read whether these are on", never "off") for
    // the first render, and `onLate` re-renders with the real answer if it lands
    // while the popup is still open.
    const _NET_CONSENT_READ_MS = 2000;
    let _netConsentGen = 0;   // which opening of #net-consent a late answer belongs to
    function _netConsentConfig(onLate) {
      const cfg = {scheduler: null, safety: null, custody: null};
      let answered = false;
      const reads = [["scheduler", "/api/scheduler/config"], ["safety", "/api/safety/settings"],
                     ["custody", "/api/custody/settings?late=0"]].map(([key, path]) =>
        api(path).then((v) => {
          cfg[key] = v;
          if (answered && onLate) onLate(Object.assign({}, cfg));
        }, () => { /* stays null: rendered as "could not read" */ }));
      const late = new Promise((res) => setTimeout(res, _NET_CONSENT_READ_MS));
      return Promise.race([Promise.all(reads), late]).then(() => {
        answered = true;
        return Object.assign({}, cfg);
      });
    }

    // THE network disclosure, one element (#net-disclosure in index.html) and this one function that draws it. It is MOVED into
    // the screen that asks (the popup, or the first-launch guide's last step) rather than copied, so two screens can never
    // tell the reader two different things. `okBtn` is that screen's consenting button.
    let _netDisclosedIn = null;   // the screen the disclosure is COMPLETE in: what a shownIn caller is checked against
    function _netDisclosureShown(host) {
      const el = document.getElementById("net-disclosure");
      return !!(el && host && _netDisclosedIn === host && host.contains(el) && el.getClientRects().length);
    }
    function _netDisclose(host, okBtn, o) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = document.getElementById("net-disclosure");
      if (el && host && el.parentNode !== host) host.appendChild(el);
      const lanesBox = document.getElementById("net-consent-lanes");
      if (lanesBox) lanesBox.textContent = "…";
      // "Go online" stays disabled until the disclosure is COMPLETE -- the lanes and the
      // interfaces both rendered, each either read or honestly marked unreadable -- so
      // consent is never clickable beside a "…" (2026-09-27 re-walk M-14). Every read
      // below settles (the lane reads are bounded, the rest fall back to a sentence),
      // so the button cannot stay disabled for good. `gen` drops a late answer from an
      // earlier opening, in the popup or in the guide.
      const gen = (_netConsentGen += 1);
      _netDisclosedIn = null;
      if (okBtn) okBtn.disabled = true;
      const current = () => gen === _netConsentGen && o.open();
      // o.enabling: the lane id this action turns on (see _laneState).
      const lanesDone = _netConsentConfig((cfg) => { if (current()) _renderNetLanes(cfg, o.enabling); })
        .then((cfg) => { if (gen === _netConsentGen) _renderNetLanes(cfg, o.enabling); })
        .catch(() => { if (gen === _netConsentGen) _renderNetLanes({}, o.enabling); });
      const box = document.getElementById("net-consent-ifaces");
      box.textContent = "…";
      const ifacesRead = api("/api/system/interfaces").then(d => {
        if (gen !== _netConsentGen) return;
        const rows = (d.interfaces || []).map(i => `${i.interface}: ${i.addresses.join(", ")}`);
        // Held (row 367): the sentence follows a language switch while the popup is open; the addresses are data.
        ooLive(box, () => (rows.length ? rows.join("\n") : t("No non-loopback network interfaces were found.")));
        box.style.whiteSpace = "pre-line";
      }).catch(() => {
        // A failed read is UNREAD, never "none were found": that would be a false claim
        // inside the disclosure itself (the batch's "unreadable, never off" rule).
        if (gen === _netConsentGen) ooLive(box, () => t("This machine's network interfaces could not be read just now."));
      });
      // The same bound as the lanes: a read still out by then is SAID to be unread
      // (the answer still replaces the sentence if it lands), never left as "…".
      const ifacesDone = Promise.race([ifacesRead, new Promise((res) => setTimeout(() => {
        if (gen === _netConsentGen && box.textContent === "…") {
          ooLive(box, () => t("This machine's network interfaces could not be read just now."));
        }
        res();
      }, _NET_CONSENT_READ_MS))]);
      return Promise.all([lanesDone, ifacesDone]).then(() => {
        if (gen !== _netConsentGen) return;
        _netDisclosedIn = host;
        if (okBtn) okBtn.disabled = false;
      });
    }

    // R822: THE ONE consent gate every action that starts network activity awaits, and it fails CLOSED. Only an
    // explicit yes (true) from the consent step lets the action start. A step that throws, or answers anything but
    // true or false, starts nothing, and the reader is told why; "Stay offline" (false) is the reader's own answer and
    // needs no message. A held job or queue stays held, with its partial kept: the caller simply does not resume it.
    async function ensureOnline(reason, opts) {
      let answer;
      try { answer = await _ensureOnlineAsk(reason, opts); }
      catch (_e) { answer = undefined; }
      if (answer === true) return true;
      if (answer !== false) {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        try { toast(t("The network consent step did not complete, so nothing was started."), "err"); } catch (_e) { /* no toast: still nothing started */ }
      }
      return false;
    }

    // The consent step itself (the popup, the already-online confirmation, the go-online of a screen that shows the disclosure). Never called
    // directly: every caller goes through ensureOnline above, so none can treat a failure here as a yes.
    async function _ensureOnlineAsk(reason, opts) {
      opts = opts || {};
      // opts.still: the caller's screen says whether the click that asked still stands (the reader may have taken it back
      // while the state was being read). A click taken back asks nothing and sends nothing.
      const takenBack = () => !!opts.still && !opts.still();
      try {
        const nm = await api("/api/system/network");
        _paintNetwork(nm.online);
        if (takenBack()) return false;
        // Already online: no popup to show. A caller whose request names something personal (a place,
        // R683) passes confirmIfOnline, and that plain confirmation is asked here, on the SAME read that
        // decided there was no popup, so no state change between two reads can skip both.
        if (nm.online) return opts.confirmIfOnline ? window.confirm(opts.confirmIfOnline) : true;
      } catch (_e) { /* fall through to consent — flipping online still asks */ }
      if (takenBack()) return false;
      if (opts.shownIn && _netDisclosureShown(opts.shownIn)) return _postGoOnline();
      const dlg = document.getElementById("net-consent");
      dlg.querySelector("#net-consent-reason b").textContent = reason;
      // A7: what this one request reveals to the host it asks (the metadata shadow),
      // when the caller knows it. Cleared on every opening so a shadow never outlives
      // the action it described.
      const shadowEl = document.getElementById("net-consent-shadow");
      if (shadowEl) { shadowEl.textContent = opts.shadow || ""; shadowEl.hidden = !opts.shadow; }
      const host = document.getElementById("net-consent-disclosure");
      const disclose = () => _netDisclose(host, document.getElementById("net-consent-ok"), { open: () => dlg.open, enabling: opts.enabling });
      disclose();
      return new Promise((resolve) => {
        const ok = document.getElementById("net-consent-ok");
        const cancel = document.getElementById("net-consent-cancel");
        const done = (val) => { dlg.close(); ok.onclick = cancel.onclick = dlg.oncancel = null; resolve(val); };
        // The click counts only beside the complete list (#14g): with the list gone, it is drawn again and nothing is sent.
        ok.onclick = async () => { if (_netDisclosureShown(host)) done(await _postGoOnline()); else disclose(); };
        cancel.onclick = () => done(false);
        dlg.oncancel = () => done(false); // Esc = stay offline
        dlg.showModal();
      });
    }

    // ---- AI-install egress window ------------------------------------------
    // Operator, 2026-08-01: install Ollama/vLLM without starting the collector --
    // "divulging your IP to ollama and vllm is not the same as divulging it to all
    // scrapped sources". This is a THIRD state, not a weakened online: the kill
    // switch stays engaged, so the collector and every other gated download keep
    // refusing themselves, and only the AI-install gates are exempted.
    //
    // Deliberately does NOT go through _postGoOnline(): that function remains the
    // one and only place that POSTs /api/system/network (invariant #14 and
    // tests/test_network_consent.py both key on it), and this path is not going
    // online. Separate endpoint, separate dialog, nothing to regress.
    // (_egressState / _egressTimer are declared above, beside _paintNetwork,
    // which reads _egressState for its third-state title.)

    // Ask before an AI install step. Returns true when the step may proceed: the operator consented just now (R763: the
    // dialog is shown every time, online or not), or, with opts.alreadyAsked, a chain that showed this dialog for all of
    // its steps still has the network it was given. Refused outright in protected mode.
    // R822: fails closed the same way as ensureOnline -- only an explicit yes starts the install step; a dialog that
    // throws or answers anything else starts nothing and says so.
    async function ensureAiEgress(reason, opts) {
      let answer;
      try { answer = await _ensureAiEgressAsk(reason, opts); }
      catch (_e) { answer = undefined; }
      if (answer === true) return true;
      if (answer !== false) {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        try { toast(t("The network consent step did not complete, so nothing was started."), "err"); } catch (_e) { /* no toast: still nothing started */ }
      }
      return false;
    }
    async function _ensureAiEgressAsk(reason, opts) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // R763: the dialog is shown EVERY time, online or not, because what it says (the download leaves outside this
      // app, not through your proxy) is true either way. Only the go-online part of it depends on the state.
      let online = false, windowOpen = false;
      try {
        const nm = await api("/api/system/network");
        _paintNetwork(nm.online);
        online = !!nm.online;
      } catch (_e) { /* never assume online */ }
      try {
        const st = await api("/api/system/egress-window");
        _paintEgressWindow(st);
        windowOpen = !!st.open;
        // Refused before the dialog, as the update refuses protected mode before its consent popup: going online
        // would not make a direct download go through the proxy, so asking would offer a choice that does not exist.
        if (st.ai_install_blocked === "protected") {
          toast(t("Protected mode is on, so the AI install did not start: it would download over a direct connection, not through your proxy. Switch to standard mode to install, or install by hand through your proxy."), "err");
          return false;
        }
        if (st.ai_install_blocked === "settings_unreadable") {  // R766: refused the same, said as what it is
          toast(t("The settings could not be read, so the AI install did not start: network actions are refused as if protected mode were on. Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in Settings and save. Then try again."), "err");
          return false;
        }
      } catch (_e) { /* fall through and ask; the server refuses protected mode on its own */ }
      // One dialog for a whole chain: its later steps do not ask again while what it allowed is still in place.
      if (opts && opts.alreadyAsked && (online || windowOpen)) return true;
      const dlg = document.getElementById("ai-egress-consent");
      if (!dlg) return undefined;     // no dialog -> never silently proceed; the gate says why (R822)
      const needsWindow = !online && !windowOpen;
      const slot = dlg.querySelector("#ai-egress-reason b");
      if (slot) ooLive(slot, () => reason || t("Install the local AI"));   // held (row 367)
      const offlineOnly = dlg.querySelector("#ai-egress-offline");
      if (offlineOnly) offlineOnly.hidden = !needsWindow;
      for (const el of dlg.querySelectorAll(".ai-eg-off")) el.hidden = !needsWindow;
      for (const el of dlg.querySelectorAll(".ai-eg-on")) el.hidden = needsWindow;
      // Row 1042: the dialog is named by the heading it shows (a hidden heading named by aria-labelledby is still read).
      dlg.setAttribute("aria-labelledby", needsWindow ? "ai-eg-h-off" : "ai-eg-h-on");
      return new Promise((resolve) => {
        const ok = document.getElementById("ai-egress-ok");
        const cancel = document.getElementById("ai-egress-cancel");
        const done = (val) => {
          dlg.close();
          ok.onclick = cancel.onclick = dlg.oncancel = null;
          resolve(val);
        };
        ok.onclick = async () => {
          if (needsWindow) return done(await _openEgressWindow());
          if (online) return done(true);
          // The window was open when the dialog appeared, but it closes itself when idle: read it again rather than
          // let a slow click be refused as airplane mode.
          let still = false;
          try { const st = await api("/api/system/egress-window"); _paintEgressWindow(st); still = !!st.open; } catch (_e) {}
          done(still ? true : await _openEgressWindow());
        };
        cancel.onclick = () => done(false);
        dlg.oncancel = () => done(false);   // Esc = do nothing
        dlg.showModal();
      });
    }

    // The single place that opens a window (mirrors _postGoOnline's discipline).
    async function _openEgressWindow() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const st = await api("/api/system/egress-window",
          {method: "POST", body: JSON.stringify({open: true})});
        _paintEgressWindow(st);
        _startEgressPoll();
        return !!st.open;
      } catch (e) {
        // api() has already normalised the payload into e.message via
        // _apiErrorMessage, so a dict-valued FastAPI `detail` never renders as
        // "[object Object]" here.
        toast(e.message, "err");
        return false;
      }
    }

    async function closeEgressWindow() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const st = await api("/api/system/egress-window",
          {method: "POST", body: JSON.stringify({open: false})});
        _paintEgressWindow(st);
        // Row 1026: closing while airplane mode is on stops the install steps that were running (the server ends their
        // child processes and waits for them); one still going after that wait is said plainly. Online, a running
        // download goes on, as the app itself is online.
        if (st && st.ai_install_still_running) {
          toast(t("Offline for this app, but the AI install it started has not stopped yet: it may still be downloading. Check the task manager."), "err");
        } else if (st && st.ai_installs_stopped) {
          toast(t("Closed. New install steps are refused again, and the install steps that were running were stopped."), "ok");
        } else {
          toast(t("Closed. New install steps are refused again; a download already running finishes on its own."), "ok");
        }
      } catch (e) { toast(e.message, "err"); }
    }

    // Render the bar. A change in the operator's network exposure must never be
    // silent, so a window CLOSING announces itself even when nothing asked --
    // including when it closed because the install failed or was cancelled.
    function _paintEgressWindow(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const bar = document.getElementById("egress-window-bar");
      const was = !!(_egressState && (_egressState.open || _egressState.past_deadline));
      _egressState = st || null;
      // R1050 (3): past the deadline, an install that started before it is still downloading: the bar stays, says so, and
      // keeps Stop beside it; the window is never shown as closed while that download is live.
      const late = !!(st && !st.open && st.past_deadline);
      const open = !!(st && st.open) || late;
      // Re-derive the airplane button's hover title from its ONE source rather
      // than duplicating the wording here: while a window is open the plain
      // "every new network request will be refused" line is false, and a hover
      // that lags the truth by a poll interval is still a hover that lies.
      if (!!was !== open && _netStateKnown) _paintNetwork(_netOnline);
      const netBtn = $("net-toggle");
      if (netBtn) netBtn.classList.toggle("egress-open", open);
      if (was && !open) {
        toast(t("The AI install window closed — the network is refused again."), "ok");
        _stopEgressPoll();
      }
      if (!bar) return;
      if (!open) { bar.hidden = true; bar.innerHTML = ""; _egressBarHtml = ""; return; }
      // "The collector is stopped" is a MEASURED read of the scheduler, not our
      // own assumption -- null means we could not measure it and we say so rather
      // than printing a reassuring "stopped" we did not check.
      const coll = st.collector_running;
      const collLine = coll === false
        ? t("Collection is stopped — no source is being contacted.")
        : coll === true
          ? t("Warning: the collector is running.")
          : t("The collector's state could not be read just now.");
      bar.hidden = false;
      const html = late ?
        `<span aria-hidden="true">⬤</span>` +
        `<span class="egress-msg"><b>${esc(t("The AI install is still downloading: it started before the window's deadline."))}</b> ` +
        `<span class="egress-sub">${esc(t("Only that download goes on; new install steps and every other request are refused. Stop ends it."))}` +
        `</span></span>` +
        `<button class="tiny secondary" id="egress-close-btn">${esc(t("Stop"))}</button>` :
        `<span aria-hidden="true">⬤</span>` +
        `<span class="egress-msg"><b>${esc(t("The AI install is allowed online."))}</b> ` +
        `<span class="egress-sub">${esc(collLine)} ` +
        `${esc(t("Which hosts the installer contacts is not restricted, and it does not use your proxy or Tor."))}` +
        `</span></span>` +
        `<button class="tiny secondary" id="egress-close-btn">${esc(t("Close now"))}</button>`;
      // Assign ONLY on a real change. This is an aria-live region, and a polite
      // region announces on every mutation -- rewriting identical markup each
      // 5 s poll would read the whole banner aloud, over and over, for the length
      // of a multi-GB download. Unchanged text must therefore be a no-op, not a
      // re-render that happens to look the same. Compared against what we last
      // WROTE, never against bar.innerHTML: the browser normalises markup on
      // read-back, so that comparison would never match and the guard would
      // silently do nothing.
      if (_egressBarHtml === html) return;
      _egressBarHtml = html;
      bar.innerHTML = html;
      const btn = document.getElementById("egress-close-btn");
      if (btn) btn.addEventListener("click", closeEgressWindow);
    }

    // Poll only WHILE a window is open (it stops itself on close), so this adds
    // no idle traffic. The GET also drives the server-side idle reap, which is
    // what closes the window after the install succeeds, fails or is cancelled.
    function _startEgressPoll() {
      if (_egressTimer) return;
      _egressTimer = setInterval(async () => {
        try { _paintEgressWindow(await api("/api/system/egress-window")); }
        catch (_e) { /* transient: keep the bar as-is, keep polling */ }
      }, 5000);
    }
    function _stopEgressPoll() {
      if (_egressTimer) { clearInterval(_egressTimer); _egressTimer = 0; }
    }

    // A window can outlive a page reload (it lives in the server process), so a
    // freshly-loaded page must discover it -- otherwise the operator would have an
    // open window with no visible indication and no way to close it.
    async function initEgressWindow() {
      try {
        const st = await api("/api/system/egress-window");
        _paintEgressWindow(st);
        if (st.open || st.past_deadline) _startEgressPoll();
      } catch (_e) { /* the bar simply stays hidden */ }
    }

    // The 5 s background poll keeps the airplane state fresh as a FALLBACK (the
    // primary repaint rides scheduler responses). Vitals are no longer polled here
    // -- they live in the task-manager window's System tab, polled only while that
    // window is open or a scrape is live (§2: vitals moved out of the chrome).
    // Adaptive background poll (audit PR G): poll at `fast` while state is changing,
    // backing off to `slow` once nothing has changed for `quietMs` — this cuts the
    // idle polling storm (field-log finding B) without adding any boot-time network.
    // State stays event-fresh because scheduler/airplane transitions push immediate
    // repaints; this governs only the passive refresh. Work pauses while the tab is
    // hidden. It self-reschedules in EVERY path, so it can neither stall nor
    // hot-spin. `fn` returns truthy when it observed a change/activity (-> reset to
    // fast). Returns {wake} to force fast from the outside.
    function _adaptivePoll(fn, {fast = 5000, slow = 20000, quietMs = 45000} = {}) {
      let lastActive = Date.now();
      const tick = async () => {
        if (!document.hidden) {
          try { if (await fn()) lastActive = Date.now(); } catch (_e) { /* transient */ }
        }
        const idle = document.hidden || (Date.now() - lastActive) > quietMs;
        setTimeout(tick, idle ? slow : fast);
      };
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) lastActive = Date.now();  // refocus -> poll fast again
      });
      tick();
      return {wake: () => { lastActive = Date.now(); }};
    }

    let _lastOnline = null;
    async function _pollNetwork() {
      if (document.hidden) return false;
      try {
        const nm = await api("/api/system/network");
        const changed = nm.online !== _lastOnline;
        _lastOnline = nm.online;
        _paintNetwork(nm.online);
        return changed;  // a flip resets the adaptive poll to fast
      } catch (_e) { return false; }
    }
    _adaptivePoll(_pollNetwork);

    async function _pollActivity() {
      try {
        const s = await api("/api/scheduler/status");
        // Honor the online flag the scheduler already reports (online = not
        // kill_switch_active()): the activity poll runs fast while a pass is live,
        // so without this it could repaint a green "Collecting…" chip AFTER airplane
        // mode paused the pass (the slower network poll lands later). Flip + repaint
        // on a change, even though setBackgroundActivity keeps the same label. (Item V)
        if (s && typeof s.online === "boolean" && s.online !== _netOnline) {
          _netOnline = s.online;
          _paintActivity();
        }
        const active = !!(s && s.active);
        setBackgroundActivity(active ? "Collecting…" : null);
        return active;  // live (fast) while a scrape runs; backs off when idle
      } catch { return false; /* transient: keep the last known state */ }
    }

    // -- Live vitals (CPU/RAM/disk + real, app-attributed scraping throughput) -- //
    // Polls /api/system/vitals (and, when the panel is open or a scrape is live,
    // /api/scheduler/activity) only while needed, so an idle app makes no extra
    // requests. Rates are derived by diffing two snapshots (cumulative counters --
    // never a guessed instantaneous value). Hosts are shown as DOMAINS, never
    // full URLs (maintainer-ruled 2026-06-10).
    let _vitalsTimer = null, _vitalsOpen = false, _vitalsPrev = null, _actData = null;
    let _covData = null, _covLoading = false, _covEq = null;
    // a11y (OO-D13-001): remember who opened a non-native dialog so focus returns.
    let _vitalsPrevFocus = null, _palPrevFocus = null;
    function _shortUrl(u) {
      if (!u) return "";
      const s = String(u).replace(/^https?:\/\//i, "").replace(/^www\./i, "");
      return s.length > 40 ? s.slice(0, 39) + "…" : s;
    }
    // A byte count as a reader of THIS language writes it (2026-09-26 click-through P8).
    // Every size used to print English units in every locale ("8.5 MB", "0 B"), and in
    // an Arabic line the bidi algorithm drew it as "MB 8.5". Now:
    //   * the UNIT is one keyed frame per unit, so a locale that writes it differently
    //     does ("{n} Mo" in fr, "{n} МБ" in ru, "{n} ميغابايت" in ar) and also decides
    //     which side of the number it sits on;
    //   * the NUMBER is formatted for the UI language -- OOI18N.current(), never the
    //     browser's locale, which the language switcher does not touch -- with Latin
    //     digits, like every other figure the app prints;
    //   * the result rides in a FIRST STRONG ISOLATE (U+2068 ... U+2069), so it stays one
    //     run inside a right-to-left line. Plain characters, not markup: they survive
    //     esc() and work in a title, a textContent or an <option>;
    //   * the number and its unit are held together by a NO-BREAK SPACE: measured at
    //     375 px in Arabic, the Storage table's narrow On-disk cell broke "17.8" from its
    //     (longer) unit onto two lines.
    // What does NOT change is the value: binary steps of 1024 under the SI-style names,
    // exactly as before. `decimals(i, v)` keeps each caller's own precision rule. A
    // `sign` ("+" or U+2212) rides in an isolate of its own WITH the digits, so a growth
    // figure keeps its sign on the number in an Arabic line too.
    function _sizeText(bytes, decimals, sign) {
      const v0 = Number(bytes);
      if (bytes == null || !isFinite(v0)) return "—";
      const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, o) => s.replace("{n}", () => o.n));
      let v = v0, i = 0;
      while (v >= 1024 && i < 4) { v /= 1024; i++; }
      const dec = decimals(i, v);
      // The NUMBER keeps the app's one ruled convention (fmtNum: Latin digits and a
      // decimal POINT in every locale, SI style), so a size never reads "35,6" beside a
      // "1.2 s" in the same panel; only the unit's written form is translated.
      let num = v.toFixed(dec);
      if (sign) num = "\u2068" + sign + num + "\u2069";
      const s = i === 0 ? TF("{n} B", { n: num })
        : i === 1 ? TF("{n} KB", { n: num })
        : i === 2 ? TF("{n} MB", { n: num })
        : i === 3 ? TF("{n} GB", { n: num })
        : TF("{n} TB", { n: num });
      return "\u2068" + s.replace(/ /g, "\u00a0") + "\u2069";
    }
    function _fmtBytes(n) {
      // Whole numbers for bytes and from 100 up; one decimal below that.
      return _sizeText(n, (i, v) => (v >= 100 || i === 0 ? 0 : 1));
    }
    // A SERVER SENTENCE the page can read back into its parts (the 2026-09-26
    // click-through's leftovers, Y9). The free-space refusals are raised in English by
    // the backup code (src/backup/artifact.py preflight_free_space, and the folder
    // backup's own check in src/backup/folder_backup.py) with sizes already written by
    // `human_bytes`, and every surface that shows a job's error showed them as sent --
    // English words and English units in every locale. Their shape is fixed, so the
    // page recognises it, rebuilds the sizes (binary steps, as `human_bytes` wrote them)
    // through `_sizeText`, and writes the sentence from a keyed frame. Anything else --
    // an error this does not know -- comes back UNCHANGED: a sentence it cannot parse
    // is shown as the server wrote it, never dropped or guessed at. The server's text
    // stays English on purpose: it is also the log line and the API's answer.
    const _OO_SPACE_WHAT = {
      "backup": "Backup", "restore": "Restore", "volume backup": "Volume backup",
      "volume backup (it first makes a temporary copy of your data)":
        "Volume backup (it first makes a temporary copy of your data)",
      "restore staging": "Unpacking the backup to restore it",
      "newsletter filter and search-index merge (no backup was written)":
        "Filtering the newsletters out of the backup copy (no backup was written yet)",
    };
    const _OO_SIZE_RE = "([0-9]+(?:\\.[0-9]+)?) (B|KB|MB|GB|TB)";
    const _OO_SPACE_RES = [
      // stream_backup.py: _staging_room (row 1331: the disk of the data folder, not the backup drive, is the one that is short)
      [new RegExp("Not enough free space on the disk of the app's data folder: the export needs about " + _OO_SIZE_RE
        + " there while it runs, and only " + _OO_SIZE_RE + " is free\\. Free up space on that disk\\. Another backup drive does not help\\."), "data_disk"],
      // artifact.py: preflight_free_space
      [new RegExp("Not enough free space for the (.+?): needs about " + _OO_SIZE_RE + ", only "
        + _OO_SIZE_RE + " free at (.+?)\\. Free up space or choose another location(, or use the "
        + "large-data/volume backup for a big corpus)?\\."), "what"],
      // folder_backup.py: the large-data folder backup's own check
      [new RegExp("Not enough free space at (.+?): needs " + _OO_SIZE_RE + ", only "
        + _OO_SIZE_RE + " free\\."), "folder"],
      // merge.py: check_memory_for_encrypted_merge (an encrypted import holds its temp
      // structures in memory, so it is refused before any row moves on a machine without it)
      [new RegExp("Not enough free memory to merge into an encrypted corpus: needs about "
        + _OO_SIZE_RE + ", only " + _OO_SIZE_RE + " available\\. Close other programs and "
        + "import again\\. Nothing was written to your corpus\\."), "memory"],
      // merge.py: the same refusal when the app itself holds at least the memory that is missing (row 823)
      [new RegExp("Not enough free memory to merge into an encrypted corpus: needs about "
        + _OO_SIZE_RE + ", only " + _OO_SIZE_RE + " available, and Open Omniscience itself holds "
        + _OO_SIZE_RE + " of this computer's memory\\. Restart the app and import again\\. "
        + "Nothing was written to your corpus\\."), "memory_app"],
    ];
    function ooServerText(msg) {
      const s = String(msg == null ? "" : msg);
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      // Row 619 (R907): a restore refused because another one into this data folder runs (src/backup/restore_claim.py BUSY).
      if (s === "Another restore is running; wait for it to finish.") return t("Another restore is running; wait for it to finish.");
      // Row 1028 (R1024): a change to annotations, collapses or dismissed cards refused because the file could not be read (src/safety/state_file.py).
      if (s === "This file could not be read just now, so nothing was changed. Try again in a moment.") return t("This file could not be read just now, so nothing was changed. Try again in a moment.");
      // Row 1127: keep each entry byte-equal to its Python constant (the test reads both).
      const _OO_WHOLE_REFUSALS = [
        // row 1525: src/reporting/signed_read.py READ_TIMEOUT
        "Reading the library for this file took too long, so nothing was written. Choose fewer articles or narrow the search, and try again.",
        // and ANOTHER_READ
        "Another evidence file or appendix is being made from your library. Wait for it to finish, then try again. Nothing was written.",
        "This action is accepted only from the app's own page; reload the page and try again.",
        "This request did not carry the app's action token (X-OO-Action-Token): reload the page and try again. A script reads the token from GET /api/legal/action-token.",
        "The AI install window reached its deadline. The download that had already started was allowed to finish, but this new install step needs the network again: allow the AI install online to continue.",
        "Network is OFF (airplane mode): refusing the next vLLM install step. Turn airplane mode off, or allow the AI install to go online on its own.",
        "Network is OFF (airplane mode): refusing to install vLLM. Turn airplane mode off, or allow the AI install to go online on its own.",
        "Network is OFF (airplane mode): refusing to download the Ollama installer. Turn airplane mode off, or allow the AI install to go online on its own.",
        "Network is OFF (airplane mode): refusing the Ollama request. Turn airplane mode off to use the local LLM.",
        "Your library is stored in several parts, and this version cannot encrypt the other parts yet. Nothing was encrypted.",
        "An import is writing a part of your library. Encrypt it once the import has finished. Nothing was encrypted.",
        "A backup or restore is working on your library's files. Encrypt once it has finished. Nothing was encrypted.",
        "The list of your library's parts could not be read, so nothing was encrypted.",
        "The app's at-rest record could not be written, so nothing was encrypted.",
        "One of the app's database files is a link that does not lead to an ordinary file, so that database was not encrypted or changed. Put the real file in place of the link, with the app closed, then try again.",
        "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. Try again when nothing else is changing the app's files.",
        "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. Its write-ahead log was already removed, so the unencrypted copy made just before (pre-encrypt-…) is the complete copy. Try again when nothing else is changing the app's files.",
        "A signing key could not be encrypted and is still stored in plain form. It still works, and the app tries again at the next unlock.",
        "None of this search's most relevant matches passes its filters, though other matching articles do; narrow the search words so the run can reach them.",
        "None of this search's most relevant matches passes its filters, and the full count could not be made; narrow the search words so the run can reach every match.",
      ];
      // Row 1127 (G-7): fixed server refusals, each one whole sentence, shown in the reader's language. The texts are the Python
      // constants, pinned by tests/test_server_refusals_translated_row1127.py: the per-start token refusals (src/api/action_token.py
      // REFUSED, and MISSING for any action sent without the token, row 1217), the AI install refusals (src/llm/install_transport.py PAST_DEADLINE_REFUSAL and the airplane-mode ones of
      // ollama.py, installer.py, vllm_lifecycle.py) and the refusals for encrypting a library stored in parts
      // (src/database/encrypt_segments.py), and an AI run's refusal when the search's cut left it nothing (src/api/selection_cut.py,
      // rows 1140/1141).
      // A background job records its error with the exception's class in front ("VllmLifecycleError: ..."): that name is the
      // code's, not words for the reader, so it is left out when the rest is one of these refusals.
      const _bare = s.trim().replace(/^(?:VllmLifecycleError|LLMUnavailable|InstallerUnavailable|EncryptToolError): /, "");
      if (_OO_WHOLE_REFUSALS.includes(_bare)) return t(_bare);
      // Rows 793 and 1505: the reasons of several stores arrive one after the other, each a whole sentence; each is said in its place,
      // and only when the rest is known too: never half a message in another language.
      for (const r of _OO_WHOLE_REFUSALS) {
        const at = _bare.indexOf(r);
        if (at < 0) continue;
        const around = [_bare.slice(0, at).trim(), _bare.slice(at + r.length).trim()], known = around.map((x) => x && ooServerText(x));
        if (around.every((x, i) => !x || known[i] !== x)) return [known[0], t(r), known[1]].filter(Boolean).join(" ");
      }
      // The same module's refusal for a part that cannot be opened: the reason is a fixed code, said as the server wrote it.
      const _partUnavail = /^Part (\d+) of your library could not be opened \((.+)\), so nothing was encrypted\.$/.exec(s.trim());
      if (_partUnavail) return tf("Part {n} of your library could not be opened ({reason}), so nothing was encrypted.", { n: _partUnavail[1], reason: _partUnavail[2] });
      const U = { B: 0, KB: 1, MB: 2, GB: 3, TB: 4 };
      const size = (n, u) => _sizeText(Number(n) * Math.pow(1024, U[u]), (i) => (i ? 1 : 0));
      // A path is Latin text inside what may be a right-to-left sentence.
      const iso = (p) => "\u2068" + p + "\u2069";
      // The commonest import failure there is, a mistyped passphrase, arrived as the
      // server's English sentence in every locale (2026-09-28 walk: "could not restore
      // this backup: wrong passphrase or the file has been altered" on the French page).
      // src/safety/crypto.py raises it bare; backup/merge.py prefixes "could not <action>
      // this backup: ". Both shapes, whole-message only, so nothing else is rewritten.
      if (/^(?:could not \w+ this backup: )?wrong passphrase or the file has been altered\.?$/i.test(s.trim())) {
        return t("Could not open this backup: the passphrase is wrong, or its files have been altered.");
      }
      // Row 1047 (audit D3-4): a restore that failed because a drive ran out of space (backup/merge.py classify_restore_error).
      // A full disk quota is its own sentence: the drive itself may have room. No free-space figure: read after the failure,
      // it is the room once the restore's partial files were removed.
      if (/^could not restore this backup: a disk quota ran out\. Free up space within your quota, then import again\.$/.test(s.trim())) {
        return t("Could not restore this backup: a disk quota ran out. Free up space within your quota, then import again.");
      }
      if (/^could not restore this backup: a drive ran out of space\. Free up space, then import again\.$/.test(s.trim())) {
        return t("Could not restore this backup: a drive ran out of space. Free up space, then import again.");
      }
      // Rows 1184 and 1185: a backup whose staged corpus the app did not make, refused whole before the merge writes
      // (src/backup/merge.py _refuse_unwindowable_keys, src/backup/staged_key.py _unknown_collation). The table and the column
      // are plain names; nothing else of the server's text is shown in another language.
      // The volume restore (and an import-queue volume item) puts "could not restore this backup: " before a refusal raised
      // while the backup is staged (backup/merge.py classify_restore_error), so the staging refusals arrive with it there. A
      // legacy single-file queue item keeps the HTTP error's own text, "400: <sentence>" or "500: could not restore ..." (row
      // 1209). Only whole sentences below are compared, so nothing else is rewritten by these strips.
      const _rs = s.trim().replace(/^(?:400|409|500): /, "").replace(/^could not restore this backup: /, "");
      const _keyRow = /^the backup's corpus table ([A-Za-z_][A-Za-z0-9_]*) holds a row whose ([A-Za-z_][A-Za-z0-9_]*) is not a whole number; it was not read$/.exec(_rs);
      if (_keyRow) {
        return tf("The backup's table {table} holds a row whose {column} is not a whole number, so the backup was not imported. Nothing was changed.", { table: iso(_keyRow[1]), column: iso(_keyRow[2]) });
      }
      const _coll = /^the backup's corpus table ([A-Za-z_][A-Za-z0-9_]*) uses a text ordering \(collation\) this app does not know; it was not read$/.exec(_rs);
      if (_coll) {
        return tf("The backup's table {table} uses a text ordering (collation) this app does not know, so the backup was not imported. Nothing was changed.", { table: iso(_coll[1]) });
      }
      const _noCol = /^the backup's corpus table ([A-Za-z_][A-Za-z0-9_]*) has no column ([A-Za-z_][A-Za-z0-9_]*), which this app always makes; it was not read$/.exec(_rs);
      if (_noCol) {
        return tf("The backup's table {table} has no column {column}, which this app always makes, so the backup was not imported. Nothing was changed.", { table: iso(_noCol[1]), column: iso(_noCol[2]) });
      }
      const _noIdx = /^the backup's corpus table ([A-Za-z_][A-Za-z0-9_]*) has no index on ([A-Za-z_][A-Za-z0-9_]*), which this app always makes; it was not read$/.exec(_rs);
      if (_noIdx) {
        return tf("The backup's table {table} has no index on {column}, which this app always makes, so the backup was not imported. Nothing was changed.", { table: iso(_noIdx[1]), column: iso(_noIdx[2]) });
      }
      // Row 1195: a staged corpus without a table this app always makes (src/backup/merge.py _refuse_unwindowable_keys).
      const _noTable = /^the backup's corpus has no table ([A-Za-z_][A-Za-z0-9_]*), which this app always makes; it was not read$/.exec(_rs);
      if (_noTable) {
        return tf("The backup has no table {table}, which this app always makes, so it was not imported. Nothing was changed.", { table: iso(_noTable[1]) });
      }
      if (_rs === "the backup's corpus uses a text ordering (collation) this app does not know; it was not read") {
        return t("The backup uses a text ordering (collation) this app does not know, so it was not imported. Nothing was changed.");
      }
      // Rows 1184/1185 (reads): the staged schema's two other new refusals (src/backup/staged_key.py check_staged_schema).
      if (_rs === "the backup's corpus holds a table whose columns could not be read; it was not read") {
        return t("The backup holds a table whose columns could not be read, so it was not imported. Nothing was changed.");
      }
      // Row 1209: a definition of a kind SQLite has but the app never writes (src/backup/staged_key.py _DEFINITION_UNKNOWN_KIND).
      if (_rs === "the backup's corpus holds a definition of an unknown kind; it was not read") {
        return t("The backup holds a database definition of a kind this app does not make, so it was not imported. Nothing was changed.");
      }
      if (_rs === "the backup's corpus holds a definition whose name or text is not text; it was not read") {
        return t("The backup holds a database definition (such as a table or index) that is not stored as text, so it was not imported. Nothing was changed.");
      }
      // Row 1209 (reads): the older staged-schema refusals (src/backup/staged_key.py check_staged_schema and the drop of
      // the backup's own triggers and views) reach the page translated on the same paths.
      if (_rs === "the backup's corpus holds a trigger this app does not make; it was not read") {
        return t("The backup holds a trigger this app does not make, so it was not imported. Nothing was changed.");
      }
      if (_rs === "the backup's corpus holds a view this app does not make; it was not read") {
        return t("The backup holds a view this app does not make, so it was not imported. Nothing was changed.");
      }
      if (_rs === "the backup's corpus holds a generated column this app does not make; it was not read") {
        return t("The backup holds a generated column this app does not make, so it was not imported. Nothing was changed.");
      }
      if (_rs === "the backup's corpus holds a virtual table this app does not make; it was not read") {
        return t("The backup holds a virtual table this app does not make, so it was not imported. Nothing was changed.");
      }
      if (_rs === "the backup's corpus holds a trigger or view that could not be removed; it was not read") {
        return t("The backup holds a trigger or view that could not be removed, so it was not imported. Nothing was changed.");
      }
      // Row 1209: the staged copy's own refusals (src/backup/staged_key.py NOT_PREPARED, IN_USE_HERE and IN_USE) reach
      // the page translated on the same paths.
      if (_rs === "the backup's copy could not be prepared for the import, so nothing was read from it") {
        return t("The backup's copy could not be prepared for the import, so nothing was read from it.");
      }
      if (_rs === "the staged copy of the backup was open elsewhere in this app, so nothing was read from it") {
        return t("The staged copy of the backup was open elsewhere in this app, so nothing was read from it.");
      }
      if (_rs === "another program is using the staged copy of the backup") {
        return t("Another program is using the staged copy of the backup.");
      }
      // R795 (row 330) and row 337: the early passphrase check's refusals (src/backup/stream_backup.py, and the import
      // queue's in src/backup/import_queue.py) and the two crypto refusals of rows 312 and 329 (src/safety/crypto.py).
      // Each is one whole sentence; a reason is one of four fixed texts, translated too, and anything else leaves the
      // message in English rather than half translated. A queue refusal is one sentence per line, translated only when
      // every line is one of these. tests/test_backup_passphrase_trust_r795.py pins these to the Python texts.
      const _OO_PASS_REASONS = [
        "this backup has no signature",
        "its signature does not match its list of volumes",
        "this backup was signed by another installation (for example another computer), so this one cannot confirm its list",
        "this installation's own signing key could not be read",
      ];
      const _ooPassLine = (raw) => {
        const line = raw.trim().replace(/^could not \w+ this backup: (?=wrong passphrase for this backup: |could not check the passphrase for this backup: |this file was not read: |this file is not the one that was checked)/i, "");
        const why = (r) => (_OO_PASS_REASONS.includes(r) ? t(r) : null);
        if (line === "wrong passphrase for this backup: its first volume matches the list of volumes signed by this installation but does not open with the passphrase given. Nothing was read past that volume and nothing was changed on this computer.") {
          return t("Wrong passphrase for this backup: its first volume matches the list of volumes signed by this installation but does not open with the passphrase given. Nothing was read past that volume and nothing was changed on this computer.");
        }
        let g = /^could not check the passphrase for this backup: its first volume does not open with the passphrase given, and the backup's list of volumes could not be authenticated \((.+)\), so a wrong passphrase cannot be told apart from a changed backup\. Nothing was read past that volume and nothing was changed on this computer\.$/.exec(line);
        if (g && why(g[1])) {
          return tf("Could not check the passphrase for this backup: its first volume does not open with the passphrase given, and the backup's list of volumes could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a changed backup. Nothing was read past that volume and nothing was changed on this computer.", { reason: why(g[1]) });
        }
        g = /^Wrong passphrase for (.+?): each backup's first volume matches its list of volumes signed by this installation but does not open with the passphrase given\. Nothing was started and nothing was changed on this computer; correct it and import again\.$/.exec(line);
        if (g) {
          return tf("Wrong passphrase for {names}: each backup's first volume matches its list of volumes signed by this installation but does not open with the passphrase given. Nothing was started and nothing was changed on this computer; correct it and import again.", { names: iso(g[1]) });
        }
        g = /^Could not check the passphrase for (.+?): its first volume does not open with the passphrase given, and the backup's list of volumes could not be authenticated \((.+)\), so a wrong passphrase cannot be told apart from a changed backup\. Nothing was started and nothing was changed on this computer\.$/.exec(line);
        if (g && why(g[2])) {
          return tf("Could not check the passphrase for {name}: its first volume does not open with the passphrase given, and the backup's list of volumes could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a changed backup. Nothing was started and nothing was changed on this computer.", { name: iso(g[1]), reason: why(g[2]) });
        }
        if (line === "this file was not read: it is not a regular file, or it is a link") {
          return t("This file was not read: it is not a regular file, or it is a link.");
        }
        if (line === "this file is not the one that was checked before reading (it was replaced or changed since); what was read must not be used") {
          return t("This file is not the one that was checked before reading (it was replaced or changed since), so what was read from it is not used.");
        }
        return null;
      };
      {
        const _lines = s.trim().split("\n");
        const _done = _lines.map(_ooPassLine);
        if (_done.every((x) => x !== null)) return _done.join("\n");
      }
      // Row 156: backup/volumes.py member_in_use, a staged member another program holds (restore
      // decrypt, lane merge). Whole-message only; the name is the member's file name.
      const _inuse = /^another program is using the staged backup member (.+) right now, so it could not be opened; try again in a moment$/.exec(s.trim());
      if (_inuse) {
        return tf("Another program is using the staged backup member {name} right now, so it could not be opened. Try again in a moment.", { name: iso(_inuse[1]) });
      }
      // Row 313: backup/folder_backup.py write_folder_backup, a folder inside the backup folder that
      // is a link. Whole-message only; the folder is a path inside the backup folder, the target where
      // the link really points.
      const _lnk0 = /^The large-data backup stopped before copying anything: the folder (.+?) inside the backup folder is a link to (.+), and a backup never writes through a link\. Replace the link with a real folder, or choose a backup folder on that other drive\.$/.exec(s.trim());
      if (_lnk0) {
        return tf("The large-data backup stopped before copying anything: the folder {folder} inside the backup folder is a link to {target}, and a backup never writes through a link. Replace the link with a real folder, or choose a backup folder on that other drive.", { folder: iso(_lnk0[1]), target: iso(_lnk0[2]) });
      }
      const _lnk1 = /^The large-data backup stopped: the folder (.+?) inside the backup folder became a link to (.+) while it ran, and nothing was written through it\. Replace the link with a real folder, or choose a backup folder on that other drive\.$/.exec(s.trim());
      if (_lnk1) {
        return tf("The large-data backup stopped: the folder {folder} inside the backup folder became a link to {target} while it ran, and nothing was written through it. Replace the link with a real folder, or choose a backup folder on that other drive.", { folder: iso(_lnk1[1]), target: iso(_lnk1[2]) });
      }
      // newsletter_export.py: a stopped newsletter-free backup. Two fixed sentences, whole-message
      // only, the second carrying a reason that is the server's own fixed text or an exception class.
      if (s.trim() === "The backup without newsletters was stopped: there is not enough free space to make the clean copy of your corpus. No new backup was written, your earlier backups are untouched, and a backup with the newsletters was not made instead. Free up space and try again.") {
        return t("The backup without newsletters was stopped: there is not enough free space to make the clean copy of your corpus. No new backup was written, your earlier backups are untouched, and a backup with the newsletters was not made instead. Free up space and try again.");
      }
      const _nf = /^The backup without newsletters was stopped: the clean copy of your corpus could not be made \((.+)\)\. No new backup was written, your earlier backups are untouched, and a backup with the newsletters was not made instead\.$/.exec(s.trim());
      if (_nf) {
        return tf("The backup without newsletters was stopped: the clean copy of your corpus could not be made ({reason}). No new backup was written, your earlier backups are untouched, and a backup with the newsletters was not made instead.", { reason: iso(_nf[1]) });
      }
      // backup/export_job.py (R701): the export's OWN fixed sentences -- its data-safety gate,
      // its refusals -- each translated whole. Kept here as a local list so every harness that
      // lifts this function carries it; tests/test_export_job.py pins it to the Python constants.
      const _OO_EXPORT_FIXED = [
        "The corpus backup could not be confirmed — aborting before the large-data files so you never get a partial backup that looks complete.",
        "The large-data copy could not be confirmed as this export's own, so this export does not count it as done.",
        "Resuming the corpus backup needs the passphrase again.",
        "Nothing to resume: this export is not paused or unfinished.",
        "A backup export is already running.",
        "A restore is in progress, so the export did not start: it would read a corpus that is being switched. Let the restore finish, then export again.",
        "This export's record names no large-data category this app knows, so there is nothing to copy.",
        "This folder is not a dated export folder.",
        "This folder carries no export request, so what is left to do there is not known.",
        "The export stopped on an internal error.",
        "The export stopped unexpectedly before it finished.",
      ];
      if (_OO_EXPORT_FIXED.includes(s.trim())) return t(s.trim());
      // backup/merge.py _EXPORT_RUNNING_REFUSAL (R712): a restore refused while a backup export runs (R701's one export job). Whole
      // message only; the job is the registry's own label, translated.
      const _ex = /^a backup export is running \((.+)\) — nothing was imported, and nothing was written to your corpus\. An import would switch the corpus the export is reading\. Let the export finish, or pause it, then import again\.$/.exec(s.trim());
      if (_ex) {
        return tf("A backup export is running ({job}). Nothing was imported and nothing in your corpus changed: an import would switch the corpus the export is reading. Let the export finish, or pause it, then import again.", {
          job: t(_ex[1]),
        });
      }
      // backup/writer_wait.py STOPPED_WHILE_WAITING (row 1110): an import's wait for other work ended by its Stop (or a wipe).
      if (s.trim() === "the import was stopped while it waited for other work to finish — nothing was imported by it") {
        return t("The import was stopped while it waited for other work to finish. Nothing was imported by it.");
      }
      // backup/merge.py _WRITER_JOBS_REFUSAL (R659): a restore refused while a background job writes to the corpus. Whole message only;
      // the jobs are the registry's own labels, each translated where the page has it, joined by "; ".
      const _wj = /^a background job is writing to your corpus \((.+)\) — nothing was imported, and nothing was written to your corpus\. What it writes during an import would be lost when your corpus is switched\. Let it finish, or stop it if it can be stopped, then import again\.$/.exec(s.trim());
      if (_wj) {
        return tf("A background job is writing to your corpus ({jobs}). Nothing was imported and nothing in your corpus changed: what it writes during an import would be lost when your corpus is switched. Let it finish, or stop it if it can be stopped, then import again.", {
          jobs: _wj[1].split("; ").map((x) => t(x)).join("; "),
        });
      }
      // Row 323 / R793: database/encrypt_tool.py room_refusal, a store not encrypted because its three copies (and its write-ahead
      // log) have no room, or because the room was not read. One or more such sentences, alone or after the partial words (the
      // caller translates those). The store is its English panel label, written back through the panel's own keys.
      const _encStore = (lab) => {
        if (lab === "Corpus") return t("Corpus");
        if (lab === "Custody log") return t("Custody log");
        if (lab === "Anchor book") return t("Anchor book");
        const lane = /^Source store \((\w+)\)$/.exec(lab);
        if (!lane) return lab;
        const word = { wiki: "Wikipedia / Wikimedia", law: "Law", osm: "Maps / OpenStreetMap", medical: "Medical papers (PubMed)" }[lane[1]];
        return tf("Source store ({kind})", { kind: word ? t(word) : lane[1] });
      };
      const _encNoRoom = new RegExp("Not enough free space to encrypt the store \"(.+?)\": it needs about " + _OO_SIZE_RE
        + " \\(three copies of the store and its write-ahead log\\), only " + _OO_SIZE_RE + " free on its drive\\. Nothing was "
        + "changed for this store\\. Free up space and press \"Encrypt corpus & custody log\" again\\.", "g");
      const _encNotRead = /The store "(.+?)" was not encrypted: whether its drive has the free space it needs could not be checked \((its size could not be read|the size of its write-ahead log could not be read|the free space on its drive could not be read)\)\. Nothing was changed for this store\. Press "Encrypt corpus & custody log" again once this is fixed\./g;
      // R794: a plaintext copy cut short whose unfinished file could not be removed; the path is said as the server wrote it.
      const _snapLeft = /A plaintext copy of the store did not finish, and the unfinished file could not be removed: an incomplete plaintext copy may still be on disk at "(.+?)"\. It is not a usable snapshot; check that file and delete it yourself\./g;
      const _snapMoved = /A plaintext copy of the store did not finish, and its private folder was moved during the copy, so the unfinished file could not be removed: an incomplete plaintext copy may still be on disk, in the folder that was at "(.+?)"\. It is not a usable snapshot; find that folder, check it and delete it yourself\./g;
      // Rows 1017/1020 (R1012, R1015): database/connect.py EXPORT_SOURCE_UNREADABLE, a store the private copy the export reads could not
      // be made from; the file name is said as the server wrote it.
      const _encSrcRO = /(\S+) could not be copied for encryption, so it was not encrypted and stays as it is/g;
      // Row 1127 (G-7): src/database/encrypt_segments.py, a part of the library left pending, with or without an earlier copy on disk.
      const _partEarlier = /An earlier, possibly unencrypted copy of part (\d+) of your library is still on the disk\. Settings > Storage lists it under earlier copies; delete it there once you no longer need it\./g;
      const _partNotYet = /Part (\d+) of your library was not encrypted yet; the same encrypt finishes it\./g;
      if (_encNoRoom.test(s) || _encNotRead.test(s) || _snapLeft.test(s) || _snapMoved.test(s) || _encSrcRO.test(s)
          || _partEarlier.test(s) || _partNotYet.test(s)) {
        _encNoRoom.lastIndex = 0; _encNotRead.lastIndex = 0; _snapLeft.lastIndex = 0; _snapMoved.lastIndex = 0; _encSrcRO.lastIndex = 0;
        _partEarlier.lastIndex = 0; _partNotYet.lastIndex = 0;
        return s
          .replace(_partEarlier, (_m, n) => tf("An earlier, possibly unencrypted copy of part {n} of your library is still on the disk. Settings > Storage lists it under earlier copies; delete it there once you no longer need it.", { n }))
          .replace(_partNotYet, (_m, n) => tf("Part {n} of your library was not encrypted yet; the same encrypt finishes it.", { n }))
          .replace(_encSrcRO, (_m, name) => tf("{name} could not be copied for encryption, so it was not encrypted and stays as it is", { name: iso(name) }))
          .replace(_snapMoved, (_m, path) => tf("A plaintext copy of the store did not finish, and its private folder was moved during the copy, so the unfinished file could not be removed: an incomplete plaintext copy may still be on disk, in the folder that was at “{path}”. It is not a usable snapshot; find that folder, check it and delete it yourself.", { path: iso(path) }))
          .replace(_snapLeft, (_m, path) => tf("A plaintext copy of the store did not finish, and the unfinished file could not be removed: an incomplete plaintext copy may still be on disk at “{path}”. It is not a usable snapshot; check that file and delete it yourself.", { path: iso(path) }))
          .replace(_encNoRoom, (_m, st, n1, u1, n2, u2) => tf("Not enough free space to encrypt the store “{store}”: it needs about {needed} (three copies of the store and its write-ahead log), only {free} free on its drive. Nothing was changed for this store. Free up space and press “{button}” again.", {
            store: _encStore(st), needed: size(n1, u1), free: size(n2, u2), button: t("Encrypt corpus & custody log"),
          }))
          .replace(_encNotRead, (_m, st, why) => tf("The store “{store}” was not encrypted: whether its drive has the free space it needs could not be checked ({reason}). Nothing was changed for this store. Press “{button}” again once this is fixed.", {
            store: _encStore(st), reason: t(why), button: t("Encrypt corpus & custody log"),
          }));
      }
      for (const [re, kind] of _OO_SPACE_RES) {
        const m = re.exec(s);
        if (!m) continue;
        const out = kind === "data_disk"
          ? tf("Not enough free space on the disk of the app's data folder: the export needs about {needed} there while it runs, and only {free} is free. Free up space on that disk. Another backup drive does not help.", {
              needed: size(m[1], m[2]), free: size(m[3], m[4]),
            })
          : kind === "memory_app"
          ? tf("Not enough free memory to merge into an encrypted corpus: needs about {needed}, only {free} available, and Open Omniscience itself holds {held} of this computer's memory. Restart the app and import again. Nothing was written to your corpus.", {
              needed: size(m[1], m[2]), free: size(m[3], m[4]), held: size(m[5], m[6]),
            })
          : kind === "memory"
          ? tf("Not enough free memory to merge into an encrypted corpus: needs about {needed}, only {free} available. Close other programs and import again. Nothing was written to your corpus.", {
              needed: size(m[1], m[2]), free: size(m[3], m[4]),
            })
          : kind === "what" && m[7]
          ? tf("{what}: not enough free space — needs about {needed}, only {free} free at {path}. Free up space or choose another location, or use the large-data/volume backup for a big corpus.", {
              what: _OO_SPACE_WHAT[m[1]] ? t(_OO_SPACE_WHAT[m[1]]) : m[1],
              needed: size(m[2], m[3]), free: size(m[4], m[5]), path: iso(m[6]),
            })
          : kind === "what"  // row 1073: a restore or the volume backup is not told to use the volume backup
          ? tf("{what}: not enough free space — needs about {needed}, only {free} free at {path}. Free up space or choose another location.", {
              what: _OO_SPACE_WHAT[m[1]] ? t(_OO_SPACE_WHAT[m[1]]) : m[1],
              needed: size(m[2], m[3]), free: size(m[4], m[5]), path: iso(m[6]),
            })
          : tf("Not enough free space at {path}: needs {needed}, only {free} free.", {
              path: iso(m[1]), needed: size(m[2], m[3]), free: size(m[4], m[5]),
            });
        return s.slice(0, m.index) + out + s.slice(m.index + m[0].length);
      }
      return s;
    }
    function _rateBytes(curr, prev, pick) {
      if (!prev) return null;
      const dt = curr.at - prev.at; if (dt <= 0) return null;
      const a = pick(curr), b = pick(prev);
      if (a == null || b == null) return null;
      return Math.max(0, (a - b) / dt);
    }
    function _vitalsShouldRun() { return _vitalsOpen || !!_bg; }
    // Cadence (field diagnostics 2026-07-01, F5 -- the idle polling storm): the panel
    // OPEN means the user is watching live vitals -> a responsive 2 s. Chip-only (a
    // background scrape with the panel CLOSED) only updates the "Collecting N/M" chip,
    // which nobody watches sub-second -> a calm 6 s. An overnight scrape had polled
    // /api/system/vitals + /api/scheduler/activity every 2 s (~28.9k scheduler/activity
    // calls contending with the encrypted DB); this cuts the closed-panel case ~3x. The
    // airplane/network state stays fresh on its OWN _adaptivePoll, so this never dulls
    // it, and opening the panel snaps back to 2 s with an immediate refresh.
    function _vitalsCadence() { return _vitalsOpen ? 2000 : 6000; }
    // Field diagnostics 2026-09-11 (A4): the previous shape called _pollVitals()
    // WITHOUT awaiting it and armed the next timer regardless, so when the server was
    // slow the polls STACKED -- the watchdog caught five concurrent
    // /api/scheduler/activity requests spaced 6.0 s apart, exactly _vitalsCadence()'s
    // closed-panel value. Five in flight against a pool that grants 8 connections is
    // the client amplifying a server stall into a server outage. _adaptivePoll above
    // already had the right shape (await fn(), THEN schedule); this matches it, so the
    // cadence is now a GAP BETWEEN POLLS rather than a rate polls are issued at.
    //
    // The generation token is the other half: _ensureVitalsPoll is called again on
    // every panel open/close and scrape transition, and an in-flight poll from the
    // previous call would otherwise arm a second chain after this one cleared the
    // timer -- the same stacking through a different door. A superseded chain retires
    // itself instead.
    let _vitalsGen = 0;
    function _ensureVitalsPoll() {
      if (_vitalsTimer) { clearTimeout(_vitalsTimer); _vitalsTimer = null; }
      const gen = ++_vitalsGen;                       // retires any in-flight chain
      if (!_vitalsShouldRun()) { _vitalsPrev = null; return; }
      const tick = async () => {
        if (gen !== _vitalsGen) return;               // superseded before this tick ran
        if (!document.hidden) {
          try { await _pollVitals(); } catch (_e) { /* transient -- keep polling */ }
        }
        if (gen !== _vitalsGen) return;               // superseded while in flight
        _vitalsTimer = _vitalsShouldRun() ? setTimeout(tick, _vitalsCadence()) : null;
      };
      tick();                                         // immediate refresh, then self-schedules
    }
    async function _pollVitals() {
      let v; try { v = await api("/api/system/vitals"); } catch { return; }
      const cur = v.scraping && v.scraping.current_fetch;
      if (_vitalsOpen || _bg) {
        try { _actData = await api("/api/scheduler/activity"); } catch { _actData = null; }
      }
      if (_bg) {
        const pg = _actData && _actData.progress;
        _curHost = pg && pg.current ? pg.current : (cur ? _shortUrl(cur.url) : null);
        _bgProgress = pg && pg.total ? {done: Math.min(pg.done + 1, pg.total), total: pg.total} : null;
        _paintActivity();
      }
      if (_vitalsOpen) { _renderVitals(v); _renderJobs(); _renderSchedule(); }
      _vitalsPrev = v;
    }
    // A duration as the locale writes it (click-through B17, T7): the unit is the keyed
    // frame the rest of the app already writes ("{n} s", "{n} min"), so a locale spells it
    // its own way and on its own side of the number; the number keeps fmtNum's convention,
    // and the "~" is a symbol, not a word.
    function _fmtDur(s) {
      if (s == null) return "—";
      const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((f, v) => String(f).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (s < 90) return "~" + TF("{n} s", {n: fmtNum(Math.max(1, Math.round(s)), 0)});
      return "~" + TF("{n} min", {n: fmtNum(Math.round(s / 60), 0)});
    }
    // The next-pass preview is served from the last good computation (the poll never waits on
    // the database pool): say so, with its age, rather than drawing an old plan as a live one.
    // Nothing is said while it is fresh, NOR while it is merely between cycles: the poll that
    // finds the preview older than 15 s is the one that starts the refresh, so on a healthy
    // machine one poll in roughly eight would have read "being refreshed" for a figure that is
    // about to be replaced. The note appears once the age passes the server's "stale" line (60 s)
    // or a refresh has failed. "computing" = nothing has been computed yet for the current
    // settings (never a preview for settings the operator has since changed).
    function _planNoteHtml(plan, t, tf) {
      if (!plan || !plan.state || plan.state === "fresh") return "";
      if (plan.state === "computing") {
        // Nothing has ever been computed for these settings: if the attempts keep failing (the
        // pool is exhausted, the case this cache exists for) say THAT, not "being computed" for ever.
        return `<div class="vnote">${esc(plan.refresh_error
          ? t("The next-pass preview could not be computed: the last attempt failed. It is tried again at the next refresh.")
          : t("The next-pass preview is being computed."))}</div>`;
      }
      if (!plan.stale && !plan.refresh_error) return "";
      const age = _fmtDur(plan.age_s);
      return `<div class="vnote">${esc((plan.refresh_error || plan.state !== "refreshing")
        ? tf("This preview is {age} old: the last refresh has not completed, so the figures may no longer be true.", {age})
        : tf("This preview is {age} old and is being refreshed in the background.", {age}))}</div>`;
    }
    // The pair the panel was last drawn from, so a language switch redraws it at once
    // (app-boot.js's oo:langchange listener) rather than on the next 2 s poll -- and from
    // the SAME two samples: re-rendering the last sample against ITSELF would compute a
    // download rate over a zero interval, i.e. no rate, where the panel showed one.
    let _vitalsLast = null;
    function repaintVitalsFromCache() {
      if (_vitalsOpen && _vitalsLast) _renderVitals(_vitalsLast.v, _vitalsLast.prev);
    }
    // The estimate's method sentence (click-through B17, T6). The server writes it in
    // English with its numbers in it, so no key could ever match it; it also sends the
    // sentence as a FRAME and the numbers apart (runner.plan_preview), and the page writes
    // the frame in the UI language with the numbers through fmtNum. A payload without the
    // frame (an older server) keeps the server's sentence rather than showing nothing.
    function _estimateMethodText(plan, tf) {
      const p = plan || {};
      if (!p.estimate_method_i18n) return p.estimate_method || "";
      const v = p.estimate_method_vars || {};
      return tf(p.estimate_method_i18n, {
        sources: fmtNum(v.sources, 0), delay: fmtNum(v.delay, 1), fetches: fmtNum(v.fetches, 1),
      });
    }
    // The database-damage notice: a file the database itself reported as damaged (database/damage.py).
    // Unlike the limits below it is a fact about the data, not about collection running, so it shows
    // whether or not the scheduler is on and in airplane mode. Frames carry no numbers; the hover is
    // the long form.
    function _damageHtml(a, t, tf) {
      const d = a && a.storage_guard && a.storage_guard.database_damage;
      if (!d || !Array.isArray(d.notes) || !d.notes.length) return "";
      // The check after an unexpected stop (database/verify.py) says how far it is, in a line of its own: it is
      // not a report of damage, so the damage hover is not drawn over it.
      const checking = d.notes.filter((n) => n.kind === "verifying")
        .map((n) => `<div class="vnote">${esc(tf(n.frame, n.vars || {}))}</div>`).join("");
      const damaged = d.notes.filter((n) => n.kind !== "verifying");
      if (!damaged.length) return checking;
      const lines = damaged.map((n) => `<div class="vwarn">${esc(tf(n.frame, n.vars || {}))}</div>`).join("");
      return checking + `<div title="${esc(t("The database reported that it could not read part of one of your data files (SQLite’s “database disk image is malformed”). An unexpected stop, a failing drive or a copy made while the file was changing can leave that behind. After an unexpected stop the app reads each table of your data files once before collection writes to them again; that check writes nothing of its own, and the pause ends by itself when it ends. The app pauses collection's writes to the file named in the sentence, so as not to make it worse. At its next start it repairs a library file the start-up check confirmed damaged: it copies every row it can still read into a new file, checks the new file and switches to it, keeps the damaged file beside it for 30 days after the new file first reads clean, and then removes that one file (and nothing else); you can remove it sooner. If the drive itself could not read a page of the damaged file, the app does not remove that file at all and says so, because a failing drive, not the file, may be why those pages could not be read. Where the sentence says how to try again, doing so tries once more: a pause the start-up check set ends only when the tables it named read clean again, and any other pause ends and stops again at the first failed read if the damage is still there. Each incident is recorded, without any article text, in the file database-damage.json in your data folder."))}">` + lines + "</div>";
    }
    // The storage guard's notice (2026-09-30, ranks 1/2/6): collection is PAUSED because the
    // database's write-ahead log is held open past this machine's limit, or the data drive is
    // nearly full. The server sends each sentence as a FRAME with its numbers (bytes) apart
    // (the estimate_method_i18n pattern), so the sentence is written in the UI language and the
    // sizes through the one byte formatter. The caveat IS the notice -- visible by default,
    // never behind a toggle -- with the method one hover away; the button is the operator's
    // OVERRIDE (R112): collection continues while the limit is still exceeded, bounded by the
    // server (it ends by itself when the cause clears, stops again at the override floor or on a
    // write error, and is refused with a sentence when it cannot be granted). While an
    // override holds the notice says so and offers no button.
    function _storageGuardHtml(a, t, tf) {
      // Only while collection is meant to be running: "Collection is paused" about a stopped
      // scheduler or airplane mode would be a claim about a state that is not the case.
      const dmg = _damageHtml(a, t, tf);
      const g = a && a.storage_guard;
      if (!g || !g.engaged || !Array.isArray(g.notes) || !g.notes.length) return dmg;
      if (!a.running || a.online === false) return dmg;
      const lines = g.notes.map((n) => {
        const vars = {};
        Object.keys(n.vars || {}).forEach((k) => { vars[k] = _fmtBytes(n.vars[k]); });
        return `<div class="vwarn">${esc(tf(n.frame, vars))}</div>`;
      }).join("");
      return dmg + `<div title="${esc(t("Measured from the size of the database’s write-ahead log and the free bytes on the drive that holds your data; no table is read. Each limit is sized from this machine: the log limit protects the next unlock’s recovery time and the drive, and the drive reserve is the larger of 1 GB (for the writes still in flight) and 2% of the drive (room for everything else that writes to it). Collection resumes by itself. “Resume anyway” forces it on while the limit is still exceeded: it stops again by itself if free space falls to the size of the log (never less than 128 MB), the room needed to write the log back into the database and finish a write, if free space cannot be read, if a write fails for lack of space, or if a second limit is crossed, and it ends when the cause clears. Quitting and reopening the app ends anything the app itself is holding open, and the log is reset when the database reopens (a very large log takes longer)."))}">` +
        lines + _storageGuardTail(g, t, tf) + "</div>";
    }
    // What stands under the notice: the button when the last sample says a click would be granted, the server's own
    // refusal sentence in its place when it would not (so no button is drawn beside "Collection
    // stays paused" to answer with that same sentence as an error), and nothing while an
    // override holds. A withdrawal note already says the refusal, so it is not said twice; a
    // payload without the preview (an older server) keeps the button.
    function _storageGuardTail(g, t, tf) {
      if (g.overridden) return "";
      const rf = g.override_refusal;
      if (!rf) return `<button class="tiny secondary" data-on-click="storageGuardResume()">${esc(t("Resume anyway"))}</button>`;
      if ((g.kinds || []).indexOf("override-withdrawn") >= 0) return "";
      const vars = {};
      Object.keys(rf.vars || {}).forEach((k) => { vars[k] = _fmtBytes(rf.vars[k]); });
      return `<div class="vnote">${esc(tf(rf.frame, vars))}</div>`;
    }
    // The two paused phases the storage guard sets, as the labels the panels show.
    // None while the operator's override holds: the loop's phase can still read paused for up to
    // one poll after "Resume anyway", and a "Paused" pill beside the "resumed by you" note says
    // two things at once.
    function _storagePausedText(phase, g) {
      // The damage pause is the database's own report, not a limit the override covers.
      if (phase === "paused-damaged") return "Paused: the database reported damage";
      // The clean stop (B2): the app is ending itself because memory stayed exhausted. Not a limit to override either.
      if (phase === "memory-stop") return "The app is stopping itself because memory stayed exhausted";
      // Nor is the check after an unexpected stop: it is the app reading its own files, never a limit to override.
      if (phase === "paused-verifying") return "Paused: checking the data files after an unexpected stop";
      // The memory guard's pause (runner.py): collection waits for memory to come back; its own Resume, not the override.
      if (phase === "paused-low-memory") return "Paused: low memory";
      if (g && g.overridden) return null;
      return { "paused-wal-pinned": "Paused: the database log has grown too large",
               "paused-low-disk": "Paused: the data drive is nearly full" }[phase] || null;
    }
    // The low-memory pause's Resume: a retry, never an override -- the guard pauses again if memory is still low.
    function _memResumeBtn(t) {
      return `<button class="tiny secondary" title="${esc(t("Collection pauses again if memory is still low."))}" data-on-click="memoryGuardResume()">${esc(t("Resume"))}</button>`;
    }
    async function memoryGuardResume() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      try {
        await api("/api/scheduler/memory-guard/resume", {method: "POST"});
        toast(t("Resumed."));
        if (typeof _pollVitals === "function") _pollVitals();
      } catch (e) { toast(e.message, "err"); }
    }
    async function storageGuardResume() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, o) => s.replace(/\{(\w+)\}/g, (m, k) => (o && o[k] != null) ? String(o[k]) : m));
      try {
        const r = await api("/api/scheduler/storage-guard/resume", {method: "POST"});
        const o = (r && r.storage_guard_override) || {};
        if (o.refused) {
          // The server could not grant it (a write just failed, free space unreadable, already at
          // the floor, or no supervisor running): its own sentence, with the sizes through the
          // page's formatter.
          const vars = {};
          Object.keys(o.refused.vars || {}).forEach((k) => { vars[k] = _fmtBytes(o.refused.vars[k]); });
          toast(tf(o.refused.frame, vars), "err");
        } else if (o.overridden) {
          toast(t("Collection resumed although the limit is still exceeded. It stops again by itself if free space falls too low."));
        } else {
          toast(t("Resumed."));
        }
        if (typeof _pollVitals === "function") _pollVitals();
      } catch (e) { toast(e.message, "err"); }
    }
    function _renderVitals(v, prev = _vitalsPrev) {
      _vitalsLast = {v, prev};
      const p = v.process || {}, sc = v.scraping || {};
      const dl = _rateBytes(v, prev, x => x.scraping && x.scraping.bytes_total);
      const a = _actData || {};
      const pg = a.progress, plan = a.plan || {}, rates = a.per_host_rates || [];
      // Every label and fixed phrase through t() at render (click-through B16, V9): the
      // panel redraws on a switch, so it cannot lean on the DOM walker's cache, and
      // "Collecting…" was never keyed at all.
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const row = (k, val) => `<div class="vr"><span>${k}</span><b>${val}</b></div>`;
      const sect = (t) => `<div class="vsect">${t}</div>`;
      // A rate is the size's own frame plus the locale's per-second frame (P8).
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, o) => s.replace(/\{(\w+)\}/g, (m, k) => (o && o[k] != null) ? String(o[k]) : m));
      const perSec = (bytes) => tf("{rate}/s", { rate: _fmtBytes(bytes) });
      // -- Now: live run progress (domains only, a real bar) ---------------- //
      let nowHtml;
      if (pg && pg.total) {
        const pct = Math.round(100 * Math.min(pg.done, pg.total) / pg.total);
        nowHtml =
          row(esc(t9("Now collecting")), `${esc(pg.current || "…")}`) +
          `<div class="cap-bar" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100">` +
          `<div class="cap-fill" style="width:${pct}%"></div><span class="cap-txt">${fmtNum(pg.done, 0)}/${fmtNum(pg.total, 0)} · ${pct}%</span></div>` +
          (pg.pages ? row(esc(t9("Pages this run")), fmtNum(pg.pages, 0)) : "");
      } else {
        const nr = a.next_run ? new Date(a.next_run) : null;
        const mins = nr ? Math.max(0, Math.round((nr - Date.now()) / 60000)) : null;
        // A pass can be ACTIVE while past the per-source scrape (progress is cleared
        // once the articles are in): show the honest PHASE so a lingering market or
        // calendar fetch reads as "finishing", not "idle" (maintainer 2026-06-18 — the
        // task-manager's whole point). Phase comes from /api/scheduler/activity.
        const _phaseTxt = {
          collecting: "Collecting articles",
          background: "Background tasks (markets · calendars · checks)",
          briefing: "Building the briefing",
        }[a.phase];
        const _pausedTxt = _storagePausedText(a.phase, a.storage_guard);
        nowHtml = row(esc(t9("Now collecting")), a.active
          ? `<span class="muted">${esc(t9(_phaseTxt || "Collecting…"))}</span>`
          : _pausedTxt
            ? `<span class="pill warn">${esc(t9(_pausedTxt))}</span>` + (a.phase === "paused-low-memory" ? " " + _memResumeBtn(t9) : "")
          : a.running
            ? `<span class="muted">${esc(t9("idle"))}</span>${mins != null ? ` · <span title="${esc(fmtDateTime(a.next_run))}">⏱ ${esc(tf("{n} min", {n: mins}))}</span>` : ""}`
            : `<span class="muted">${esc(t9("scheduler stopped"))}</span>`);
      }
      // -- Next pass: targets as domain chips + the honest estimate --------- //
      const chips = (plan.next_targets || []).map(d => `<span class="cap-chip">${esc(d)}</span>`).join("");
      const extra = Math.max(0, (plan.planned_total || 0) - (plan.next_targets || []).length);
      const planHtml = (plan.planned_total || plan.estimated_seconds != null || plan.state === "computing") ?
        sect(esc(t9("Next pass"))) + _planNoteHtml(plan, t9, tf) +
        (plan.state === "computing" ? "" : row(esc(t9("Targets")), `${plan.planned_total || 0}`)) +
        (chips ? `<div class="cap-chips">${chips}${extra ? `<span class="cap-chip muted">${ooLtrIsolate("+" + extra)}</span>` : ""}</div>` : "") +
        (plan.estimated_seconds != null
          ? row(esc(t9("Estimated duration")), `${_fmtDur(plan.estimated_seconds)}`) +
            `<div class="vnote">${esc(_estimateMethodText(plan, tf))}</div>`
          : "") : "";
      // -- Per-source rates: the app's OWN fetches, discrete ---------------- //
      const rateHtml = rates.length
        ? sect(esc(t9("Per-source download rate"))) +
          rates.map(r => `<div class="vr vr-dim"><span>${esc(r.host)}</span>` +
            `<b>${esc(perSec(r.kbps * 1024))} <span class="muted">· ${_fmtBytes(r.bytes)} · ${r.fetches}×</span></b></div>`).join("") +
          `<div class="vnote">${esc(t9("Measured from this app’s own responses (bytes ÷ transfer time) — not a system network counter."))}</div>`
        : "";
      // -- System: the hardware row, compact -------------------------------- //
      // Keyed (the 2026-09-26 leftovers, Y9): "Scraping ↓" had no key at all, and "total"
      // was welded into the middle of a text node the i18n walker can never match, so all
      // three read English in every locale. "Memory" is translated here too rather than
      // left to the walker, so the row's two halves come from the same call.
      const sysHtml = sect(esc(t9("System"))) +
        row(esc(t9("CPU")), p.cpu_percent == null ? "—" : p.cpu_percent + "%") +
        row(esc(t9("Memory")), _fmtBytes(p.rss_bytes)) +
        row(esc(t9("Scraping ↓")), (dl == null ? "—" : esc(perSec(dl))) +
            ` <span class="muted">· ${esc(tf("total {size}", { size: _fmtBytes(sc.bytes_total) }))} · ${sc.fetches_total||0}×</span>`);
      $("vitals-body").innerHTML = _storageGuardHtml(a, t9, tf) + nowHtml + planHtml + _budgetHtml(a) + rateHtml + sysHtml + _sessionHtml(v.session);
      $("vitals-note").innerHTML = "";
    }
    // The session line (2026-09-18, maintainer-asked with the chronology): the three
    // numbers a returning operator wants beside the vitals -- up since the last
    // restart, restarts since the ledger began, how the previous session ended --
    // read from /api/system/vitals' `session` block (the session ledger, cached
    // server-side). Absent when the ledger has nothing; never a fabricated count.
    // The full picture (the timeline, the stretches, the 72 h bar) lives in
    // Settings -> Advanced -> Diagnostics -> Chronology.
    // A one-time toast on the first load after the app stopped itself for memory (B2). Acknowledged per stop, in the browser only:
    // the stop's own time is the key, so a second stop toasts again and a reload does not.
    async function memoryStopNoticeOnce() {
      try {
        const v = await api("/api/system/vitals");
        const prev = v && v.session && v.session.previous_session_end;
        if (!prev || prev.stopped_for !== "memory") return;
        const key = "oo.memstop.ack";
        let seen = null;
        try { seen = localStorage.getItem(key); } catch (e) { /* private window: toast every load rather than never */ }
        const stamp = String(prev.at || "unknown");
        if (seen === stamp) return;
        try { localStorage.setItem(key, stamp); } catch (e) { /* not remembered */ }
        const t9 = (window.OOI18N && window.OOI18N.t) ? window.OOI18N.t : (x => x);
        toast(t9("The app stopped itself last time because memory stayed exhausted. Your saved data was not touched, and work that was in progress then was not finished. Start collection again when you are ready."), "err");
      } catch (e) { /* the vitals are best-effort; a missing notice is not an error */ }
    }
    function _sessionHtml(s) {
      if (!s) return "";
      const t9 = (window.OOI18N && window.OOI18N.t) ? window.OOI18N.t : (x => x);
      const tf = (window.OOI18N && window.OOI18N.tf)
        ? window.OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      // Each unit is its keyed frame ("{n} h", "{n} min" …), never a welded "7 m"
      // (click-through B19, Q8).
      const dur = (sec) => (window.ooTimeline ? window.ooTimeline.fmtDur(sec, tf)
        : (sec == null ? "—" : tf("{n} s", { n: fmtNum(Math.round(sec), 0) })));
      const row = (k, val, title) =>
        `<div class="vr"><span>${esc(k)}</span><b${title ? ` title="${esc(title)}"` : ""}>${esc(val)}</b></div>`;
      const rows = [];
      rows.push(row(t9("Up since the last restart"), dur(s.since_last_restart_s)));
      if (s.restarts_since_ledger_start != null) {
        rows.push(row(t9("Restarts"),
          tf("{n} since {when}", { n: s.restarts_since_ledger_start, when: s.ledger_since ? fmtDateTime(s.ledger_since) : "—" }),
          t9("Boots recorded by the session ledger after its first line; sessions before the ledger existed are unknown.")));
      }
      const prev = s.previous_session_end;
      if (prev) {
        // A session the app ended itself because memory stayed exhausted says so, and its hover carries the caveat (B2).
        const stoppedForMemory = prev.stopped_for === "memory";
        const how = stoppedForMemory ? t9("Stopped itself — memory stayed exhausted")
          : prev.clean === true ? t9("clean shutdown") : (prev.clean === false ? t9("unclean end") : t9("end with no time"));
        rows.push(row(t9("Previous session"), `${how} · ${prev.at ? fmtDateTime(prev.at) : "—"}`,
          stoppedForMemory ? t9("The app ended this session itself because available memory stayed at the floor while collection was paused, and the memory it held did not come back. Your saved data was not touched. Work that was in progress when it stopped was not finished, and stays stopped until you start it again.") : (prev.basis || "")));
      }
      if (s.longest_stretch_s != null) rows.push(row(t9("Longest continuous stretch"), dur(s.longest_stretch_s)));
      return `<div class="vsect">${esc(t9("Sessions"))}</div>` + rows.join("") +
        `<div class="vnote">${esc(t9("From the session ledger. The timeline, the stretches and the 72 h bar are under Settings → Advanced → Diagnostics → Chronology."))}</div>`;
    }
    // S04-13 S1 (Q1012 = a). The per-PROCESS bandwidth budget, drawn where the
    // question is asked. The figures are composed server-side by ONE module
    // (src/scheduler/process_budget) from the governor's own knobs — there is no
    // second target here or anywhere else, which is the whole ruling.
    //
    // WHAT IT DELIBERATELY DOES NOT DRAW, and why each refusal is not a "—":
    //   * No pass running (or a payload predating this field) renders NOTHING. A
    //     budget row over an idle app is a measurement of nothing.
    //   * An unmeasurable download contributes NO row, never a 0. "No download is
    //     running", "it started a second ago" and "its bytes stopped" are three
    //     different facts and the samplers already tell them apart; summing any of
    //     them into a zero is the fabricated measurement this whole chain refuses.
    //   * A partial total says so IN WORDS, because a lower bound presented as a
    //     total is the same fabrication pointing the other way.
    //
    // UNITS: kbit/s (kilobits, decimal) — the unit `collect_target_kbps` is really
    // in, and the one the Settings speed slider already prints. The TOP-BAR knob's
    // hover and two toasts in app-sources.js called the same value 500 kibibytes per second,
    // wrong by 8.192x, until PF08 = a (2026-09-30) changed the words to kbit/s.
    //
    // The prose is composed HERE from keyed templates, never piped from the
    // server's own `budget_reason`: a backend `reason` field is English, and a
    // caveat surface ships x12.
    function _budgetHtml(a) {
      const t9 = (window.OOI18N && window.OOI18N.t) ? window.OOI18N.t : (s => s);
      const tf = (window.OOI18N && window.OOI18N.tf)
        ? window.OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const b = a && a.collect_perf && a.collect_perf.process_budget;
      if (!b) return "";
      const rows = [];
      const row = (k, val) =>
        `<div class="vr"><span>${esc(k)}</span><b>${esc(val)}</b></div>`;
      rows.push(row(t9("Budget"), b.budget_kbps == null
        ? t9("Maximum — no ceiling")
        : tf("{rate} kbit/s", { rate: b.budget_kbps })));
      if (b.process_kbps != null) {
        rows.push(row(t9("Measured (whole process)"),
          tf("{rate} kbit/s", { rate: b.process_kbps })));
      }
      // Drawn ONLY when a download is genuinely measuring. Its absence is the
      // honest state, and the note below says which kind of absence it is.
      if (b.downloads_measured && b.downloads_kbps != null) {
        rows.push(row(t9("of which file downloads"),
          tf("{rate} kbit/s", { rate: b.downloads_kbps })));
      }
      const notes = [];
      if (b.over_budget && b.downloads_measured && b.downloads_kbps != null
          && b.budget_kbps != null && b.downloads_kbps > b.budget_kbps) {
        // The governor's only lever is the collector's fetch permits, so say so
        // rather than let an operator read one-worker collection as a broken
        // collector.
        notes.push(tf("A file download alone is using {rate} kbit/s of the {budget} kbit/s budget — reducing collection cannot recover it.",
          { rate: b.downloads_kbps, budget: b.budget_kbps }));
      }
      if (b.partial) {
        notes.push(t9("Some downloads cannot be measured yet, so this figure is a lower bound."));
      }
      notes.push(t9("The whole process is held to this rate — the collector’s fetches plus every file download — measured by the app itself, never a system network counter."));
      return `<div class="vsect">${esc(t9("Collection speed"))}</div>` + rows.join("") +
        notes.map(n => `<div class="vnote">${esc(n)}</div>`).join("");
    }
    // ---- T9: the visible-jobs section of the task manager ---- //
    let _jobsData = null;
    // The two resumable bulk-download kinds (wiki dumps + OSM regions) share the
    // SAME control grammar: pause (running) / up-down reorder (queued) / resume
    // (paused/failed). The reorder endpoint differs per kind (each manager owns
    // its own queue), so jobMove takes the kind. The id is "<prefix>:<key>"; the
    // key may itself contain ':' so slice after the FIRST colon, never a fixed N.
    const _isDownloadKind = (k) => k === "wiki-dump" || k === "osm-map";
    // Local DB work: resumable from a cursor, and never a network fetch, so a resume
    // needs no consent popup (jobResume's `local`).
    const _LOCAL_JOB_KINDS = new Set(["reindex", "keyword-fold", "search-reindex"]);
    const _dlKey = (j) => j.id.slice(j.id.indexOf(":") + 1);
    const _reorderEndpoint = (k) => k === "osm-map" ? "/api/jobs/osm/reorder" : "/api/jobs/dumps/reorder";
    // PERF-09. The rate is the OWNER's measurement (the download loop's own
    // bytes-over-time), never a client-side division of two polled counters —
    // that would be measuring the task manager's adaptive poll as much as the
    // transfer, and could not see a pause at all.
    //
    // WHAT IT DELIBERATELY DOES NOT DRAW: an unmeasured rate renders NOTHING.
    // A "0 B/s" or a "—" beside a download that simply started a second ago
    // would be a number where there is no measurement, and a "not measured yet"
    // label on every row is noise nobody reads. The ONE not-measured case worth
    // drawing is a STALL — a running download whose bytes stopped — because
    // that is a real measurement of a different quantity and it is exactly what
    // an operator staring at a stuck transfer needs to see.
    function _rateNote(j, t) {
      const tf = (window.OOI18N && window.OOI18N.tf)
        ? window.OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const r = j && j.rate;
      if (!r) return "";
      if (r.measured && r.bytes_per_s != null) {
        const speed = tf("{rate}/s", { rate: _fmtBytes(r.bytes_per_s) });
        const eta = r.eta_seconds != null
          ? " · " + tf("{time} left", { time: _fmtDur(r.eta_seconds) }) : "";
        const why = t("Measured by the download itself: bytes it received, over the wall clock since the measurement window opened. Not an estimate made in the browser.");
        return ` · <span title="${esc(why)}">${esc(speed)}${esc(eta)}</span>`;
      }
      // A stall is only meaningful for a download that is supposed to be moving.
      // The hover carries a KEYED explanation rather than the server's own
      // reason string: that reason is value-bearing (it names a window in
      // seconds), so no fixed key could ever match it and t() would fall back to
      // English on all eleven other locales while looking translated.
      if (r.idle_s != null && j.state === "running") {
        const why = t("No bytes have arrived for a while. The download is still open — it may be a slow or stalled server — and it resumes from where it stopped.");
        return ` · <span title="${esc(why)}">${esc(
          tf("no data for {time}", { time: _fmtDur(r.idle_s) }))}</span>`;
      }
      return "";
    }
    // WHY a download is not moving (S04-08's S5, Q1014): who paused it, or the
    // failure verbatim. Before, a download held by airplane mode read as a bare
    // "paused", the same as one the operator stopped, and a failed one showed no reason
    // at all, though the owner kept it: a proxy that refused was invisible here.
    function _jobWhy(j, t) {
      // The Wikipedia walk says WHY it waits (airplane mode, no usable proxy, the budget),
      // keyed x12 through its detail frame. It is not a download, so none of the lines
      // below apply to it.
      // The article list's index build and the repair of a damaged library file draw their detail the same way: the
      // "saving waits" caveat while they run, the numbers of the repair, and the keyed reason a refusal carries (the
      // row's own error is English only). The daily keyword counts' build (R625) draws its "day N of M" line. The
      // re-index drain and the keyword indexes' rebuild (R825) draw "rebuilding the keyword indexes: N of M", or why
      // it waits for memory or disk space.
      // Row 1110: any job paused for an import says so (its keyed "Paused while an import runs" line), whatever its kind.
      if (j.kind === "wiki-walk" || j.kind === "article-indexes" || j.kind === "repair-database" || j.kind === "keyword-day-counts"
          || j.kind === "reindex-resume" || j.kind === "keyword-indexes" || j.kind === "mention-places" || (j.state === "paused" && String(j.detail_i18n || "").startsWith("Paused while an import runs; "))) {
        const line = j.detail ? _framedText(j.detail, j.detail_i18n, j.detail_vars, t) : "";
        return line ? `<div class="muted" style="font-size:11px">${esc(line)}</div>` : "";
      }
      if (!_isDownloadKind(j.kind) && !(j.kind === "osm-update" && j.held_by)) return "";  // R772: a held daily update says why too
      let line = "";
      if (j.state === "queued" && j.held_by) {
        // R768/R769: held by a transport change; it never starts on its own, only by "Resume the queue"
        line = j.held_by === "settings" ? t("Held because the safety settings could not be read: nothing is sent until they can be read again. Resume the queue once they can be read.")
          : j.held_by === "unprotected" ? t("Held because protected mode was switched off: this download had started, or was queued, through your proxy. It does not go on over the direct connection until you resume the queue.")
          : j.held_by === "proxy" ? t("Held because the proxy was changed: this download had started, or was queued, through another proxy. Resume the queue to download it through the proxy now set.")
          : j.held_by === "unverified" ? t("Held because the app cannot confirm the transport this download was queued under: it was queued before the app was restarted or updated. Resume the queue to download it through the transport now in force.") : t("Held because protected mode was switched on: this download had started, or was queued, over a direct connection. Resume the queue to download it through your proxy.");
      } else if (j.state === "paused") {
        if (j.paused_by === "airplane") line = t("Paused by airplane mode. Resume asks to go online first.");
        else if (j.paused_by === "operator") line = t("Paused by you.");
        else if (j.paused_by === "restart") line = t("Paused when the app stopped mid-download; the partial file is kept.");
      } else if (j.state === "failed" && j.error) {
        // The reader's own separator (ooLabelText): a welded ": " printed "失败： HTTP 503"
        // in Chinese, a Latin space after a full-width colon (2026-09-27 re-walk O-5).
        line = ooLabelText(t("Failed"), j.error);
        // Row 821: a transient failure retries by itself; say when, and which attempt.
        if (j.retry_in_s != null) line += " · " + _retryLine(t, j);
      }
      return line ? `<div class="muted" style="font-size:11px">${esc(line)}</div>` : "";
    }

    // A job's percent as a WHOLE number (click-through B17, T5): the fold and the re-index
    // publish one decimal ("86.8%"), which says nothing the exact count beside it does not.
    // It never reads 100 while work is left -- a rounded "100%" on a running row is a
    // finished job that is not finished -- so 99.5 and up stays 99 until the count is full.
    function _jobPct(p) {
      const done = Number(p.done) || 0, total = Number(p.total) || 0;
      if (total > 0 && done >= total) return 100;
      const raw = (typeof p.percent === "number" && isFinite(p.percent)) ? p.percent
        : (total > 0 ? 100 * done / total : 0);
      return Math.min(99, Math.max(0, Math.round(raw)));
    }
    // A job label that carries a value travels as a keyed FRAME plus its values
    // (`label_i18n` / `label_vars`, beside the unchanged English `label` -- src/api/jobs.py),
    // so a locale writes the whole sentence and orders it itself (click-through B17, T11).
    // A number goes through fmtNum; `language` is a language CODE, written as the name in
    // the UI language; anything else is data, held in an isolate so a Latin title or path
    // stays one run inside a right-to-left sentence. A fixed label is still a key: t().
    // A language CLDR cannot name (it hands the code back: "simple") keeps the server's
    // English sentence whole rather than print the code where a name belongs. A value that
    // is itself {i18n, vars} is a keyed phrase ("Large data", a backup phase, "3 volumes")
    // and is written in the UI language by these same rules (click-through B19).
    function _jobLabel(j, t) {
      if (!j.label_i18n) return t(j.label || "");
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((f, v) => String(f).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const vars = j.label_vars || {}, out = {};
      for (const k of Object.keys(vars)) {
        const x = vars[k];
        if (typeof x === "number") out[k] = fmtNum(x, 0);
        else if (x && typeof x === "object" && x.i18n)
          out[k] = _jobLabel({ label: x.i18n, label_i18n: x.i18n, label_vars: x.vars || {} }, t);
        else if (k === "language") {
          const code = String(x == null ? "" : x);
          // A code with a subtag ("be-tarask", "zh-min-nan") is its own edition, and
          // ooLangName names its base: the English sentence is the honest one there.
          if (/[-_]/.test(code)) return t(j.label || "");
          const name = typeof ooLangName === "function" ? ooLangName(code, "") : "";
          const shown = typeof ooLangCode === "function" ? String(ooLangCode(code) || "") : "";
          if (!name || name.toLowerCase() === code.toLowerCase()
              || (shown && name.toLowerCase() === shown.toLowerCase())) return t(j.label || "");
          out[k] = name;
        } else out[k] = "\u2068" + String(x == null ? "" : x) + "\u2069";
      }
      return tf(j.label_i18n, out);
    }
    // A LINE that travels as English text plus its keyed frame -- a job's `detail` beside
    // `detail_i18n` / `detail_vars`, a result's `paused_reason` beside its `_i18n` twin
    // (src/jobs/background.py Framed) -- written by _jobLabel's rules. With no frame the
    // English line is data and is shown as given (click-through B19, Q12).
    function _framedText(text, frame, vars, t) {
      if (!frame) return String(text == null ? "" : text);
      return _jobLabel({ label: text, label_i18n: frame, label_vars: vars || {} }, t);
    }

    function _jobRow(j, queuedKeysByKind, t) {
        const pill = j.state === "running" ? "ok" : (j.state === "failed" ? "err" : "warn");
        let prog = "";
        if (j.progress && j.progress.total) {
          const pct = _jobPct(j.progress);
          // EVERY progress was formatted as BYTES, but four producers publish counts
          // (items/stages/files/articles) -- so a re-index of 700,000 articles read
          // "700 kB / 1.4 MB" and a one-item import read "1 B / 1 B". The unit was
          // already travelling with the numbers; nothing read it. A progress with NO unit
          // is a plain count: every producer names bytes when it means bytes, so reading
          // an unnamed number as bytes put "3 B / 12 B" on a count (click-through B19, Q12).
          const unit = j.progress.unit || "";
          const amount = unit === "bytes"
            ? `${_fmtBytes(j.progress.done)} / ${_fmtBytes(j.progress.total)}`
            : `${fmtNum(j.progress.done, 0)} / ${fmtNum(j.progress.total, 0)}` + (unit ? ` ${esc(t(unit))}` : "");
          prog = `<div class="cap-bar" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><i style="width:${pct}%"></i></div>` +
                 `<div class="muted" style="font-size:11px">${amount}${_rateNote(j, t)} · ${ooLtrIsolate(pct + "%")}</div>`;
        }
        const acts = [];
        if (j.id === "collect:current") acts.push(`<button class="tiny danger" title="${esc(t("Stopping collection engages the network kill switch — the app goes offline."))}" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Stop"))}</button>`);
        // A background AI run that outlives its tab offers Stop when its owner can stop between articles (jobs.py, detached_stream.py).
        if (String(j.id).startsWith("task:") && Array.isArray(j.actions) && j.actions.includes("stop"))
          acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Stop"))}</button>`);
        if (_isDownloadKind(j.kind) && j.state === "running") acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Pause"))}</button>`);
        // Row 821: Pause on a download waiting to retry stops the automatic retry.
        if (_isDownloadKind(j.kind) && j.state === "failed" && j.retry_in_s != null) acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Pause"))}</button>`);
        if (_isDownloadKind(j.kind) && j.state === "queued") {
          const k = _dlKey(j), keys = queuedKeysByKind[j.kind] || [], idx = keys.indexOf(k);
          if (idx > 0) acts.push(`<button class="tiny secondary" data-on-click="jobMove(${esc(JSON.stringify(k))}, -1, ${esc(JSON.stringify(j.kind))})" title="${esc(t("Move earlier in the queue"))}">\u2191</button>`);
          if (idx >= 0 && idx < keys.length - 1) acts.push(`<button class="tiny secondary" data-on-click="jobMove(${esc(JSON.stringify(k))}, 1, ${esc(JSON.stringify(j.kind))})" title="${esc(t("Move later in the queue"))}">\u2193</button>`);
          acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Cancel"))}</button>`);
        }
        // Paused/failed downloads gain a Resume control (start() continues the
        // partial file). It routes through the ONE network-consent popup.
        if (_isDownloadKind(j.kind) && (j.state === "paused" || j.state === "failed"))
          acts.push(`<button class="tiny secondary" data-on-click="jobResume(${esc(JSON.stringify(j.id))})">${esc(t("Resume"))}</button>`);
        // The local DB-writer jobs (the whole-corpus re-index, the keyword fold, the search
        // re-index) draw the controls the server lists in `actions` for their state: pause
        // (running) stops between batches; resume continues from the persisted cursor, so
        // closing the tab never restarts one from the beginning. "cancel" on a RUNNING job
        // is the same pause and is not drawn twice; on a stopped keyword fold it discards
        // the saved cursor (jobs.py), the only place a paused fold can be abandoned.
        if (_LOCAL_JOB_KINDS.has(j.kind)) {
          const a = Array.isArray(j.actions) ? j.actions : [];
          if (a.includes("pause"))
            acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Pause"))}</button>`);
          if (a.includes("resume"))
            acts.push(`<button class="tiny secondary" data-on-click="jobResume(${esc(JSON.stringify(j.id))}, true)">${esc(t("Resume"))}</button>`);
          if (a.includes("cancel") && !a.includes("pause") && j.kind === "keyword-fold")
            acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Cancel"))}</button>`);
        }
        // Local work the server lists actions for, drawn as listed (R600's second PR): the bulk
        // summary & translation queue (a waiting run's Cancel; the paused queue's Resume / Cancel)
        // and the Insights backlog drain (Cancel). Local model and DB work: a resume asks nothing.
        if (j.kind === "llm-bulk-queue" || j.kind === "insights-backlog" || j.kind === "mention-places" || j.kind === "reindex-backlog") {
          const a = Array.isArray(j.actions) ? j.actions : [];
          if (a.includes("resume"))
            acts.push(`<button class="tiny secondary" data-on-click="jobResume(${esc(JSON.stringify(j.id))}, true)">${esc(t("Resume"))}</button>`);
          if (a.includes("cancel"))
            acts.push(`<button class="tiny secondary" data-on-click="jobCancel(${esc(JSON.stringify(j.id))})">${esc(t("Cancel"))}</button>`);
        }
        // Row 1232: an import run that left backups out at its start (passphrase) says how many; the import view names them.
        if (j.id === "import-queue" && Number(j.items_left_out) > 0)
          prog += `<div class="muted" style="font-size:11px">${esc(ooLabelText(t("Left out"), fmtNum(Number(j.items_left_out), 0)))}</div>`;
        const qpos = j.queue_position ? ` <span class="muted">#${j.queue_position} ${esc(t("in queue"))}</span>` : "";
        // A fixed job label is keyed ×12; one carrying a value arrives as a frame (_jobLabel).
        return `<div style="display:flex;align-items:center;gap:8px;padding:3px 0;flex-wrap:wrap">` +
          `<span class="pill ${pill}">${esc(t(j.state))}</span><b style="font-size:12.5px">${esc(_jobLabel(j, t))}</b>${qpos}` +
          `<span style="margin-inline-start:auto;display:flex;gap:4px">${acts.join("")}</span>` +
          `<div style="flex-basis:100%">${prog}${_jobWhy(j, t)}</div></div>`;
    }
    async function _renderJobs() {
      const elA = $("jobs-body"), elQ = $("queue-body");
      if (!elA && !elQ) return;
      try { _jobsData = await api("/api/jobs"); }
      catch { if (elA) elA.innerHTML = ""; if (elQ) elQ.innerHTML = ""; return; }
      _paintJobs();
    }
    // Render from the cached _jobsData (no fetch) — so an optimistic reorder can move
    // a row INSTANTLY before the backend round-trip (maintainer 2026-06-21: prioritising
    // in the task manager must visually move the item).
    function _paintJobs() {
      const elA = $("jobs-body"), elQ = $("queue-body");
      if (!elA && !elQ) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (!_jobsData) return;
      const jobs = (_jobsData.jobs || []).filter(j => j.state !== "done");
      // Queue = jobs waiting their turn (each manager's single-download queue, in
      // order). Per-kind queued keys (dumps + OSM each have their OWN order), so a
      // reorder up/down never crosses kinds.
      const queued = jobs.filter(j => j.state === "queued")
                         .sort((a, b) => (a.queue_position || 0) - (b.queue_position || 0));
      const queuedKeysByKind = {};
      for (const j of queued) if (_isDownloadKind(j.kind))
        (queuedKeysByKind[j.kind] = queuedKeysByKind[j.kind] || []).push(_dlKey(j));
      // Active = everything else that is not done (a running pass, downloading
      // dumps, the in-flight fetch, the idle loop, paused/failed downloads).
      const active = jobs.filter(j => j.state !== "queued");
      if (elA) {
        // Row 821: ONE "Resume all" over every paused, failed or held download (the transport named first, R772).
        const stuck = jobs.filter(j => _isDownloadKind(j.kind) && (j.state === "paused" || j.state === "failed" || j.held_by));
        const allBtn = _resumeAllButton(t, stuck);
        const all = allBtn ? `<div style="padding:2px 0 6px">${allBtn}</div>` : "";
        elA.innerHTML = `<div class="vsect">${esc(t("Active"))}</div>` + all + (active.length
          ? active.map(j => _jobRow(j, queuedKeysByKind, t)).join("")
          : `<div class="muted" style="font-size:12px;padding:2px 0 6px">${esc(t("Nothing running right now — active tasks (a collection pass, downloads, the fetch on the wire) appear here."))}</div>`);
      }
      if (elQ) {
        // R768: protected mode (or unreadable settings) HELD the queue; ONE control resumes it, in order, after the consent popup
        const heldJob = queued.find(j => j.held_by);
        const held = heldJob
          ? `<div style="padding:2px 0 6px"><button class="tiny" title="${esc(t("Resume every held download, in queue order, through the transport now in force."))}" data-on-click="jobResumeQueue(${esc(JSON.stringify(heldJob.resume_token || ""))})">${esc(_resumeQueueLabel(t, heldJob.resume_transport))}</button></div>`
          : "";
        let qHtml = `<div class="vsect">${esc(t("Queue"))}</div>` + held + (queued.length
          ? queued.map(j => _jobRow(j, queuedKeysByKind, t)).join("")
          : `<div class="muted" style="font-size:12px;padding:2px 0 6px">${esc(t("The queue is empty — downloads waiting their turn appear here, in order; use the arrows to reorder them."))}</div>`);
        // Read-only "Up next" preview of the COLLECTION pass order. The download
        // queue above is a fixed, reorderable list; the collection order is NOT — it
        // is re-randomised every pass (stratified by language + tag), so we show it
        // as an informative preview, never as reorderable rows (would imply a fixed
        // queue that doesn't exist). Reuses the plan already in _actData (the same
        // /api/scheduler/activity the window polls — no new endpoint, no new poll).
        const plan = (_actData && _actData.plan) || {};
        const ups = plan.next_targets || [];
        const tfQ = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((f, v) => String(f).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        if (ups.length) {
          const more = Math.max(0, (plan.planned_total || 0) - ups.length);
          qHtml += `<div class="vsect">${esc(t("Up next this pass"))}</div>` +
            _planNoteHtml(plan, t, tfQ) +
            `<div class="cap-chips">` +
            ups.map(d => `<span class="cap-chip">${esc(d)}</span>`).join("") +
            (more ? `<span class="cap-chip muted">${ooLtrIsolate("+" + more)}</span>` : "") + `</div>` +
            `<div class="muted" style="font-size:11px;padding:2px 0 6px">` +
            esc(t("Order is re-randomised every pass — stratified by language and tag, not a fixed queue.")) +
            `</div>`;
          // Show the ACTUAL strata the pass interleaves by (#5): the languages & tags
          // present, with real counts — not just the claim "stratified". A "·"-prefixed
          // key is the unknown/untagged bucket (shown muted). Sampled from the next
          // sources, re-randomised every pass (the note above already states it).
          const st = plan.strata || {};
          const _stratHtml = (rows) => (rows || []).map(x => {
            const bucket = String(x.key || "").startsWith("·");
            const label = bucket ? esc(t(x.key === "·untagged" ? "untagged" : "unknown")) : esc(x.key);
            return `<span class="cap-chip${bucket ? " muted" : ""}">${label}<span class="muted"> ·${x.n}</span></span>`;
          }).join("");
          if ((st.languages || []).length) {
            qHtml += `<div class="vrow"><span class="vk">${esc(t("Languages"))}</span>` +
              `<span class="vv cap-chips">${_stratHtml(st.languages)}</span></div>`;
          }
          if ((st.tags || []).length) {
            qHtml += `<div class="vrow"><span class="vk">${esc(t("Tags"))}</span>` +
              `<span class="vv cap-chips">${_stratHtml(st.tags)}</span></div>`;
          }
        } else if (plan.state === "computing") {
          // Nothing has been computed yet (or the settings just changed): say so under the same
          // heading rather than drawing nothing, as the Next pass section already does.
          qHtml += `<div class="vsect">${esc(t("Up next this pass"))}</div>` + _planNoteHtml(plan, t, tfQ);
        }
        elQ.innerHTML = qHtml;
      }
    }
    async function jobCancel(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      try {
        const r = await api(`/api/jobs/${encodeURIComponent(id)}/cancel`, {method: "POST"});
        if (typeof r.online === "boolean") _paintNetwork(r.online);
        toast(r.detail ? t(r.detail) : t("Cancelled."));   // a fixed detail is keyed ×12
        _renderJobs();
      } catch (e) { toast(e.message, "err"); }
    }
    async function jobResume(id, local) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // A resume re-opens a network fetch -> the ONE consent popup first
      // (invariant #14; a no-op when already online). The download path itself
      // still refuses while the kill switch is engaged. A LOCAL job (`local`: a
      // re-index or the keyword fold) opens no connection, so it asks nothing.
      if (!local && (typeof ensureOnline !== "function" || !await ensureOnline(t("Resume a paused download")))) return;
      try {
        const r = await api(`/api/jobs/${encodeURIComponent(id)}/resume`, {method: "POST"});
        toast(r.detail ? t(r.detail) : t("Resumed."));
        _renderJobs();
      } catch (e) { toast(ooServerText(e.message), "err"); }
    }
    // Row 821: "Retrying in {n} min (attempt {k} of {max})" for a download waiting to retry by itself (whole minutes, at least 1).
    function _retryLine(t, j) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((f, v) => String(f).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return tf("Retrying in {n} min (attempt {k} of {max})",
        {n: Math.max(1, Math.ceil((Number(j.retry_in_s) || 0) / 60)), k: j.attempts || 1, max: j.max_attempts || ""});
    }
    // Row 821: "Resume all" names the transport BEFORE the click, as the queue's button does (R772).
    function _resumeAllLabel(t, transport) {
      if (transport === "proxy") return t("Resume all through your proxy");
      if (transport === "direct") return t("Resume all over the direct connection");
      return t("Resume all");
    }
    // Row 821: the button, when any download is paused, failed or held; ``rows`` carry resume_transport and resume_token.
    // ``scope`` "wiki" keeps it to the Wikipedia dumps (the Wikipedia downloads panel); empty = every download (the task manager).
    function _resumeAllButton(t, rows, scope) {
      const r = (rows || []).find(x => x.resume_token);
      if (!r) return "";
      const sc = scope === "wiki" ? "wiki" : "";
      const tip = sc === "wiki"
        ? t("Resume every paused, failed or held Wikipedia download, in queue order, through the transport now in force.")
        : t("Resume every paused, failed or held download, in queue order, through the transport now in force.");
      return `<button class="tiny secondary" title="${esc(tip)}" data-on-click="jobResumeAll(${esc(JSON.stringify(r.resume_token || ""))}, ${esc(JSON.stringify(sc))})">${esc(_resumeAllLabel(t, r.resume_transport))}</button>`;
    }
    // Row 821: "Resume all" -- the queue's ONE resume (R768) over every paused and failed download too. It re-opens fetches, so
    // the ONE consent popup comes first (invariant #14); the server refuses the click if the transport changed since (R772).
    async function jobResumeAll(token, scope) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (typeof ensureOnline !== "function" || !await ensureOnline(t("Resume all"))) return;
      try {
        await api("/api/jobs/queue/resume", {method: "POST", body: JSON.stringify({transport: String(token || ""), all: true, scope: scope === "wiki" ? "wiki" : ""})});
        toast(t("Resumed."));
        _renderJobs();
        if (typeof loadWikiDumps === "function" && document.getElementById("dump-table")) loadWikiDumps();
      } catch (e) { toast(t(e.message), "err"); _renderJobs(); }
    }
    // R772: the queue's resume button says, BEFORE the click, which transport it resumes over (the server's reading).
    function _resumeQueueLabel(t, transport) {
      if (transport === "proxy") return t("Resume the queue through your proxy");
      if (transport === "direct") return t("Resume the queue over the direct connection");
      return t("Resume the queue");
    }
    // R768's queue ruling: the ONE control that resumes every held download, in queue order. It re-opens fetches, so the ONE
    // consent popup comes first (invariant #14); each download then starts under the transport now in force and its own rules.
    // ``token`` is the transport the button named (R772): the server refuses the click if the transport changed since.
    async function jobResumeQueue(token) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (typeof ensureOnline !== "function" || !await ensureOnline(t("Resume the queue"))) return;
      try {
        await api("/api/jobs/queue/resume", {method: "POST", body: JSON.stringify({transport: String(token || "")})});
        toast(t("Resumed."));
        _renderJobs();
      } catch (e) { toast(t(e.message), "err"); _renderJobs(); }
    }
    async function jobMove(key, dir, kind) {
      const jobs = (_jobsData && _jobsData.jobs) || [];
      const queuedJobs = jobs.filter(j => j.state === "queued" && j.kind === kind)
                             .sort((a, b) => (a.queue_position || 0) - (b.queue_position || 0));
      const queued = queuedJobs.map(_dlKey);
      const i = queued.indexOf(key);
      if (i < 0 || i + dir < 0 || i + dir >= queued.length) return;
      [queued[i], queued[i + dir]] = [queued[i + dir], queued[i]];
      // OPTIMISTIC: renumber the cached jobs to the new order and repaint NOW, so the
      // row visibly moves immediately (the backend round-trip + next poll reconcile it).
      queued.forEach((k, idx) => {
        const j = queuedJobs.find(x => _dlKey(x) === k);
        if (j) j.queue_position = idx + 1;
      });
      _paintJobs();
      try { await api(_reorderEndpoint(kind), {method: "POST", body: JSON.stringify({keys: queued})}); _renderJobs(); }
      catch (e) { toast(e.message, "err"); _renderJobs(); }   // revert to backend truth on failure
    }
    // ---- Schedule tab (CLAUDE.md #20 REMAINING "Sources/Schedule") ---- //
    // Reads the SAME _actData that _pollVitals already fetched from
    // /api/scheduler/activity (no new endpoint, no extra poll). Renders only
    // REAL scheduler facts: whether collection is running/idle/stopped, the
    // current pass progress (DOMAIN only — never a full URL), the cadence
    // (continuous vs every interval_minutes), the last run, and the backend's
    // OWN next_run timestamp. The next-pass time is NEVER fabricated as a
    // precise countdown — its method (last run + the inter-pass gap) is stated
    // in the #oo-tip hover bubble. Honest empty state when nothing is scheduled.
    // THE TASK MANAGER'S REPAINT (row 367), from app-boot.js's ONE oo:langchange listener: the Active and Queue
    // lists, the Schedule and the Coverage are drawn again from what they last read -- never a fetch, and nothing
    // for a panel never drawn. A Coverage read in flight draws its own result when it lands.
    function repaintTaskManager() {
      // Only panels that show a list are redrawn: a failed /api/jobs read empties both and keeps _jobsData, and a
      // switch must not bring that older list back as if it were current.
      const ja = $("jobs-body"), jq = $("queue-body");
      if (_jobsData && ((ja && ja.childNodes.length) || (jq && jq.childNodes.length))) _paintJobs();
      const sb = $("sched-tm-body");
      if (sb && sb.childNodes.length) _renderSchedule();
      const cb = $("cov-tm-body");
      if (cb && cb.childNodes.length && !_covLoading) _renderCoverage();
    }
    // What an answer marked `fetch_mode_changed` says (row 1349): a change of the fetch mode stopped the work, not airplane mode.
    function ooFetchModeStopText() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      return t("The fetch mode was changed, or the safety settings could not be read, so this stopped before its end. Start it again to fetch under the settings now in force.");
    }
    // The same, for an answer or an error that carries the fetcher's own refusal; anything else is returned as it came.
    function ooFetchModeWords(text) {
      return /the fetch mode was changed or the safety settings cannot be read/.test(String(text == null ? "" : text))
        ? ooFetchModeStopText() : text;
    }
    function _renderSchedule() {
      const el = $("sched-tm-body");
      if (!el) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const a = _actData;
      if (!a) {  // the activity poll has not landed yet (or failed transiently)
        el.innerHTML = `<div class="muted" style="font-size:12px;padding:2px 0 6px">` +
          `${esc(t("No collection scheduled or running right now — when collection is on, the schedule appears here."))}</div>`;
        return;
      }
      const s = a.settings || {};
      const pg = a.progress;
      const row = (k, val) => `<div class="vr"><span>${k}</span><b>${val}</b></div>`;
      const sect = (x) => `<div class="vsect">${x}</div>`;
      // -- State: the real thread state, never a simulated "healthy" ---------- //
      let stateHtml;
      const pausedTxt = _storagePausedText(a.phase, a.storage_guard);
      if (a.active) {
        stateHtml = `<span class="pill ok">${esc(t("running — collection in progress"))}</span>`;
      } else if (pausedTxt) {
        stateHtml = `<span class="pill warn">${esc(t(pausedTxt))}</span>` + (a.phase === "paused-low-memory" ? " " + _memResumeBtn(t) : "");
      } else if (a.running) {
        stateHtml = `<span class="pill ok">${esc(t("running"))}</span>`;
      } else {
        stateHtml = `<span class="pill">${esc(t("stopped"))}</span>`;
      }
      // -- Current pass progress (domains only, the real bar) ----------------- //
      let nowHtml;
      if (pg && pg.total) {
        const pct = Math.round(100 * Math.min(pg.done, pg.total) / pg.total);
        nowHtml = row(t("Current pass"),
            `${esc(pg.current || "…")}`) +
          `<div class="cap-bar" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100">` +
          `<div class="cap-fill" style="width:${pct}%"></div><span class="cap-txt">${pg.done}/${pg.total} · ${pct}%</span></div>`;
      } else {
        nowHtml = row(t("Current pass"), `<span class="muted">${esc(t("idle — no pass in flight"))}</span>`);
      }
      // -- Cadence: continuous (the default) vs a fixed interval -------------- //
      // No bare "every"/"min" fragments (the i18n engine does not interpolate):
      // each branch is ONE complete translatable phrase; the real interval is
      // shown as a separate number so the figure stays honest and locale-clean.
      let cadence;
      if (s.continuous) {
        cadence = `<span title="${esc(t("Continuous: passes run back-to-back with only a short gap while online. Going offline stops the loop."))}">${esc(t("continuous (back-to-back passes)"))}</span>`;
      } else {
        const mins = s.interval_minutes != null ? esc(String(s.interval_minutes)) : "—";
        cadence = `<span title="${esc(t("Legacy cadence: one pass, then wait the interval before the next."))}">` +
          `<b>${mins}</b> ${esc(t("minutes between passes"))}</span>`;
      }
      // -- Next pass: the backend's REAL next_run; method stated, not faked --- //
      let nextHtml;
      if (!a.running) {
        nextHtml = row(t("Next pass"), `<span class="muted">${esc(t("not scheduled — collection is stopped"))}</span>`);
      } else if (a.active) {
        nextHtml = row(t("Next pass"), `<span class="muted">${esc(t("a pass is running now"))}</span>`);
      } else if (a.next_run) {
        // next_run is a real server timestamp (last run + the inter-pass gap).
        // We show the honest relative time; the exact local moment + the method
        // live in the hover bubble — never a precise live countdown we invent.
        nextHtml = row(t("Next pass"),
          `<span title="${esc(fmtLocal(a.next_run))} · ${esc(t("Computed as the last run plus the inter-pass gap; robots delays can stretch it."))}">` +
          `${esc(fmtRelative(a.next_run))}</span>`);
      } else {
        nextHtml = row(t("Next pass"), `<span class="muted">${esc(t("scheduled — timing not yet known"))}</span>`);
      }
      // -- Last run (read straight from the scheduler) ------------------------ //
      const lastHtml = a.last_run
        // Row 478: a PAST moment, so fmtAgo ("3 h ago"); fmtRelative is future-only and said "any moment now".
        ? row(t("Last run"), `<span title="${esc(fmtLocal(a.last_run))}">${esc(fmtAgo(a.last_run))}</span>`)
        : row(t("Last run"), `<span class="muted">${esc(t("no run yet"))}</span>`);
      // No "Mode" row: the scheduler mode was RETIRED (Q1020 = a, b45bed19), so the
      // row it fed read "Mode" beside nothing, in every state (2026-09-27 re-walk T-5).
      // -- A resume still waiting for the previous pass (SCHED-1, 2026-09-24) --- //
      // Before this, a resume that ran out of retries left collection OFF with one log
      // line; a field machine sat five days that way. Now it is pending, and shown.
      const rp = a.resume_pending;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      const pendingHtml = rp
        ? `<div class="vr"><span>${esc(t("Resume pending"))}</span><b><span title="${esc(t("An exclusive operation (an import, a restore, a release run) paused collection while a pass was running. Collection starts again the moment that pass finishes winding down, unless airplane mode is on."))}">`
          + `${esc(tf("waiting for the previous pass to finish (since {when})", { when: fmtLocal(rp.since) }))}</span></b></div>`
        : "";
      el.innerHTML =
        sect(t("Collection")) +
        `<div class="vr"><span>${esc(t("State"))}</span><b>${stateHtml}</b></div>` +
        _storageGuardHtml(a, t, tf) +
        ((a.last_result && a.last_result.fetch_mode_changed && !a.active)
          ? `<div class="vwarn">${esc(t("The last pass stopped before its end because the fetch mode was changed or the safety settings could not be read. The sources it had left go first in the next pass."))}</div>` : "") +
        pendingHtml +
        nowHtml +
        _concurrencyHtml(a.concurrency, pg, t, row, sect) +
        sect(t("Schedule")) +
        `<div class="vr"><span>${esc(t("Cadence"))}</span><b>${cadence}</b></div>` +
        nextHtml + lastHtml +
        _housekeepingHtml(a.housekeeping, t, row, sect) +
        `<div class="vnote">${esc(t("These are the scheduler’s own facts — the schedule is managed in Settings. Times are relative; hover for the exact local moment and the method."))}</div>`;
    }
    // P5 (2026-09-10): why a pass may be running fewer workers than configured.
    // Both caps existed in the payload's own subsystems and NEITHER reached this
    // window: the learned ceiling was rendered only inside the diagnostics report,
    // and the machine-floor worker cap only into a log line. So a pass running one
    // worker of a configured fifty — measured at 1.91 -> 0.45 articles/s over a slow
    // transport, and persisting across restarts — was indistinguishable here from
    // "the app got slow".
    //
    // Numbers are drawn ONLY where they were measured (invariant #20's rule for the
    // per-job rate, applied to the same kind of question): the live permit count is
    // absent between passes rather than shown as 0, because 0 workers and no pass in
    // flight are different facts. Each figure is a bare number beside a complete
    // translatable phrase — the i18n engine does not interpolate.
    function _concurrencyHtml(c, pg, t, row, sect) {
      if (!c || typeof c !== "object") return "";
      if (c.read === false) {
        return sect(t("Workers")) + row(t("Why the limit"),
          `<span class="pill warn" title="${esc(String(c.reason || ""))}">` +
          `${esc(t("the concurrency limits could not be read"))}</span>`);
      }
      const rows = [];
      // Live permits: only while a pass is actually in flight.
      if (pg && pg.permits != null) {
        rows.push(row(
          `<span title="${esc(t("The permit count the bandwidth governor is running right now. Absent between passes — there is nothing to count."))}">${esc(t("Fetching now"))}</span>`,
          `${esc(String(pg.permits))}`));
      }
      if (c.effective_max != null) {
        rows.push(row(
          `<span title="${esc(t("What this pass may ramp to: the smaller of the measured ceiling and the machine-floor cap."))}">${esc(t("Limit this pass"))}</span>`,
          `${esc(String(c.effective_max))}`));
      }
      if (c.configured != null) {
        rows.push(row(
          `<span title="${esc(t("Your collection-parallelism setting. It is never rewritten — the limits above only bound what one pass spends."))}">${esc(t("Configured maximum"))}</span>`,
          `${esc(String(c.configured))}`));
      }
      // Why — the one thing a reader wants first, and the two causes kept APART
      // because they have different remedies.
      const learned = c.learned_ceiling != null, floored = c.floor_cap != null;
      // The hovers are TRANSLATED, never the backend's own English `method`/`reason`.
      // renderMachineFloor set that precedent for the same payload: a bubble is a
      // caveat surface, and the informed-consent rule puts every caveat in 12 locales.
      // The env-var token is appended raw because it is a literal to type, not prose.
      const learnedWhy = t("This machine reduced its own worker count under memory pressure. The collector starts there next pass instead of walking the same descent again.");
      const floorWhy = t("A machine below the memory floor is held to a smaller fan-out until you turn it back on.");
      let why;
      if (learned && floored) {
        why = `<span class="pill warn" title="${esc(learnedWhy)} ${esc(floorWhy)}">` +
          `${esc(t("both a measured memory back-off and the machine floor"))}</span>`;
      } else if (learned) {
        why = `<span class="pill warn" title="${esc(learnedWhy)}">` +
          `${esc(t("this machine backed off under memory pressure, so the ramp is capped"))}</span>`;
      } else if (floored) {
        const hint = c.override_env ? ` (${c.override_env}=1)` : "";
        why = `<span class="pill warn" title="${esc(floorWhy)}${esc(hint)}">` +
          `${esc(t("this machine is below the memory floor, so the fan-out is capped"))}</span>`;
      } else {
        why = `<span class="muted">${esc(t("nothing is holding it back — the full configured maximum is available"))}</span>`;
      }
      // NOT a `.vr` row: its value is clamped to 160px with an ellipsis, which is right
      // for a figure and destroys a sentence -- the browser click-through showed
      // "this machine backed o…" running off the panel, i.e. the one thing this whole
      // section exists to let an operator READ. A wrapping line instead.
      rows.push(`<div class="vnote"><span>${esc(t("Why the limit"))}</span> ${why}</div>`);
      if (learned) {
        rows.push(`<div class="vnote">${esc(t("The measured ceiling relaxes after passes that see no pressure and is removed once it reaches your configured maximum. It is a cache of a measurement, never a setting — deleting data/collect_capacity.json forgets it immediately."))}</div>`);
      }
      return sect(t("Workers")) + rows.join("");
    }
    // The last housekeeping lane's own tallies, rendered from what it ACTUALLY
    // reported — the calendar-feed verification rides the collect pass now
    // (there is no manual button), so this is where a user sees it happening.
    // Absent keys render nothing rather than a fabricated zero: a lane that did
    // not run this pass has no number to show.
    function _housekeepingHtml(hk, t, row, sect) {
      if (!hk || typeof hk !== "object") return "";
      if (hk.skipped) {
        return sect(t("Background work")) +
          row(t("Housekeeping"), `<span class="muted">${esc(t("paused — airplane mode is engaged"))}</span>`);
      }
      const cal = hk.calendar;
      if (!cal || typeof cal !== "object") return "";
      const rows = [];
      // A broken verification is SAID, never hidden behind an absent row — the
      // absence of a number must not read the same as "nothing was due".
      if (cal.verify_error) {
        rows.push(row(t("Calendar feeds checked"),
          `<span class="pill warn" title="${esc(String(cal.verify_error))}">${esc(t("check failed — see the diagnostics log"))}</span>`));
      }
      if (cal.verified != null) {
        const ok = cal.verified_ok || 0, bad = cal.verified_failed || 0;
        rows.push(row(
          `<span title="${esc(t("Calendar feeds are checked a few at a time on each pass, never at startup. A feed that fails is re-checked after 1 month, then 2, 4 and 6 — capped, so it is never written off."))}">${esc(t("Calendar feeds checked"))}</span>`,
          `${cal.verified} <span class="muted">· ${ok} ${esc(t("reachable"))} · ${bad} ${esc(t("failed"))}</span>`));
      }
      if (cal.imported != null) {
        const off = cal.backed_off
          ? ` <span class="muted">· ${cal.backed_off} ${esc(t("waiting on a re-check"))}</span>` : "";
        rows.push(row(t("Calendar events imported"), `${cal.imported}${off}`));
      }
      return rows.length ? sect(t("Background work")) + rows.join("") : "";
    }
    // Per-tag scraping COVERAGE (the "how far has collection reached" view).
    // Lazy: fetched only when the Coverage subtab is opened (its own read-only
    // endpoint, NOT part of the 2 s vitals poll), cached in _covData, refreshable.
    async function loadTagCoverage(force) {
      const el = $("cov-tm-body");
      if (!el) return;
      if (_covData && !force) { _renderCoverage(); return; }
      if (_covLoading) return;
      _covLoading = true;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      ooLiveHtml(el, () => `<div class="muted" style="font-size:12px;padding:2px 0 6px">${esc(t("Loading coverage…"))}</div>`);
      try { _covData = await api("/api/scheduler/coverage"); }
      catch { _covData = null; }
      // The per-language equilibrium lever is OPTIONAL (default off) — best-effort,
      // its absence never blocks the coverage view.
      try { _covEq = await api("/api/scheduler/equilibrium"); }
      catch { _covEq = null; }
      _covLoading = false;
      _renderCoverage();
    }
    function _renderEquilibrium(t) {
      const e = _covEq;
      if (!e) return "";
      const sect = (x) => `<div class="vsect">${x}</div>`;
      if (!e.enabled) {
        return sect(t("Language equilibrium")) +
          `<div class="vr"><span>${esc(t("Cadence lever"))}</span><b><span class="pill">${esc(t("off"))}</span></b></div>` +
          `<div class="vnote">${esc(t("Optional: re-check over-represented languages less often to steer the corpus mix toward a target you set in Settings. Off = the pure random rotation. Never excludes a source."))}</div>`;
      }
      const langs = Object.keys(e.target || {}).sort((a, b) => (e.target[b] - e.target[a]));
      const rows = langs.map(l => {
        const cur = Math.round(100 * ((e.corpus_shares || {})[l] || 0));
        const tgt = Math.round(100 * (e.target[l] || 0));
        const pace = (e.pace || {})[l];
        const paceTxt = (pace != null && pace < 1)
          ? `<span class="muted" title="${esc(t("Re-check cadence multiplier (1 = full speed)"))}">· ${esc(t("pace"))} ${pace.toFixed(2)}</span>` : "";
        return `<div class="vr"><span>${esc(l.toUpperCase())}</span>` +
          `<b>${cur}% <span class="muted">→ ${tgt}%</span> ${paceTxt}</b></div>`;
      }).join("");
      return sect(t("Language equilibrium")) +
        `<div class="vr"><span>${esc(t("Cadence lever"))}</span><b><span class="pill ok">${esc(t("on"))}</span></b></div>` +
        rows +
        `<div class="vnote">${esc(t("Corpus share → target; over-represented languages are re-checked less often (pace < 1). A cadence nudge, never an exclusion — set in Settings."))}</div>`;
    }
    function _covBar(reach, fresh, total) {
      // A single honest bar: reach fills it (fresh is the brighter leading part);
      // the unfilled remainder is what has not been reached yet. Counts only.
      const rp = total ? Math.round(100 * reach / total) : 0;
      const fp = total ? Math.round(100 * fresh / total) : 0;
      return `<div class="cap-bar" role="progressbar" aria-valuenow="${rp}" aria-valuemin="0" aria-valuemax="100">` +
        `<div class="cap-fill" style="width:${rp}%;opacity:.55"></div>` +
        `<div class="cap-fill" style="width:${fp}%"></div>` +
        `<span class="cap-txt">${reach}/${total} · ${rp}%</span></div>`;
    }
    function _covFailedHover(r) {
      // R848: a failed check shows its REASON CLASS (the record keeps the HTTP status it named, or none), never an address.
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const v = r || {};
      const said = tf("{http_4xx} HTTP 4xx · {http_5xx} HTTP 5xx · {none} no HTTP status (a network error or a refusal) · {other} other",
        {http_4xx: v.http_4xx || 0, http_5xx: v.http_5xx || 0, none: v.no_http_status || 0, other: v.other || 0});
      // Row 1341: named only when there is one, since most installs never see it.
      return v.not_parsed ? said + " · " + tf("{n} answered but not read by the app (unreadable, or past its own time, memory or size limit)", {n: v.not_parsed}) : said;
    }
    function _renderCoverage() {
      const el = $("cov-tm-body");
      if (!el) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const d = _covData;
      if (!d) {
        el.innerHTML = `<div class="muted" style="font-size:12px;padding:2px 0 6px">` +
          `${esc(t("Coverage is unavailable right now."))} ` +
          `<button class="lnk" data-on-click="loadTagCoverage(true)">${esc(t("Retry"))}</button></div>`;
        return;
      }
      const tot = d.totals || {};
      const tags = d.tags || [];
      const reachedTags = tags.filter(x => x.reached > 0).length;
      const sect = (x) => `<div class="vsect">${x}</div>`;
      const head =
        sect(t("Collection coverage")) +
        `<div class="vr"><span>${esc(t("Tags with any coverage"))}</span><b>${reachedTags}/${tags.length}</b></div>` +
        `<div class="vr"><span>${esc(t("RSS sources reached"))}</span><b>${tot.reached || 0}/${tot.total || 0} · ${Math.round(100 * (tot.reach_pct || 0))}%</b></div>` +
        `<div class="vr"><span>${esc(t("Fresh in the last N hours"))}</span><b title="${esc(ooLabelText(t("Freshness window (hours)"), d.fresh_window_hours))}">${tot.fresh || 0} · ${Math.round(100 * (tot.fresh_pct || 0))}%</b></div>` +
        (tot.failed ? `<div class="vr"><span>${esc(t("Failed on their last check"))}</span><b title="${esc(_covFailedHover(tot.failed_by_reason))}">${tot.failed}</b></div>` : "") +
        (tot.backed_off ? `<div class="vr"><span>${esc(t("Backed off (de-churn, not failures)"))}</span><b>${tot.backed_off}</b></div>` : "") +
        // Row 532: read, but the newest pass deferred entries to the site's own Crawl-delay and stored nothing.
        (tot.deferred ? `<div class="vr"><span>${esc(t("Deferred: the site asks for a longer wait than a pass allows"))}</span><b>${tot.deferred}</b></div>` : "") +
        (d.crawl_sources ? `<div class="vr"><span>${esc(t("Crawl sources (reach not tracked)"))}</span><b>${d.crawl_sources}</b></div>` : "");
      // Per-tag rows, least-reached first (the backend already sorts them so —
      // the honest worklist of what still needs a pass).
      const rows = tags.map(x => {
        const badges = [];
        if (x.failed) badges.push(`<span class="muted" title="${esc(_covFailedHover(x.failed_by_reason))}">${x.failed} ${esc(t("failed"))}</span>`);
        if (x.not_read) badges.push(`<span class="muted">${x.not_read} ${esc(t("not read"))}</span>`);
        if (x.backed_off) badges.push(`<span class="muted">${x.backed_off} ${esc(t("backed off"))}</span>`);
        if (x.deferred) badges.push(`<span class="muted">${x.deferred} ${esc(t("deferred"))}</span>`);
        if (x.crawl) badges.push(`<span class="muted">${x.crawl} ${esc(t("crawl"))}</span>`);
        return `<div class="cov-row" style="padding:4px 0">` +
          `<div style="display:flex;justify-content:space-between;gap:8px">` +
          `<b style="font-size:12px">${esc(x.tag)}</b>` +
          `<span class="muted" style="font-size:11px">${badges.join(" · ")}</span></div>` +
          _covBar(x.reached, x.fresh, x.total) + `</div>`;
      }).join("");
      el.innerHTML = head + _renderEquilibrium(t) + sect(t("By tag")) + (rows || `<div class="muted">${esc(t("No tagged sources yet."))}</div>`) +
        `<div class="vnote">${ooSaidHtml(d, "method")} ${ooSaidHtml(d, "caveat")} ` +
        `<button class="lnk" data-on-click="loadTagCoverage(true)">${esc(t("Refresh"))}</button></div>`;
    }

    // The arbitration ASK (ruled): a new heavy task while one runs is offered
    // a choice, never silently piled up. Dumps queue automatically (real
    // queue); collect/import ask proceed-or-wait.
    async function arbitrate(actionLabel, note) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      let d; try { d = await api("/api/jobs"); } catch { return true; }
      // Parallel across kinds is the DEFAULT (maintainer-amended): a wiki
      // dump downloading never blocks or nags article collection — only a
      // real DB-writer collision asks.
      if (!d.db_writers_busy) return true;
      const busy = (d.busy_with || []).join(", ");
      // "network task" was wrong for the collision this actually fires on -- it fires
      // ONLY on db_writers_busy, and a re-index is not a network task. Re-keyed, not
      // re-worded around, so the twelve reviewed translations carry the new claim.
      // The reader's own separator (ooLabelText): welded, zh read "…写入数据库： re-index"
      // (2026-09-27 re-walk O-5).
      return confirm(`${ooLabelText(t("Another job is writing to the database"), busy)}\n\n`
        + (note ? note + "\n\n" : "")
        + `${t("Start anyway? (Cancel waits — the running task keeps the bandwidth and the database writer to itself.)")} ${actionLabel}`);
    }

    // Task-manager window subtab switch (Tasks / System). The render targets
    // (#jobs-body, #vitals-body) are unchanged — the poll keeps filling them; we
    // only show/hide the panel that wraps each.
    function tmSelectTab(key) {
      document.querySelectorAll("#vitals-pop .tm-panel").forEach(p =>
        p.style.display = (p.id === "tm-" + key) ? "" : "none");
      // Repaint the Schedule panel from the data the poll ALREADY cached, so
      // switching to it is instant (no new fetch); the 2 s poll keeps it fresh.
      if (key === "schedule") _renderSchedule();
      if (key === "coverage") loadTagCoverage();
      // The storage footprint is a recursive disk walk — measure it lazily when the System
      // tab is opened (cached; the vitals poll never triggers it), so opening the tab is snappy.
      if (key === "system") renderStorageFootprint("vitals-storage");
      // The K1–K14 measures (R751(c)): one cheap GET, re-read each time the tab opens.
      if (key === "system") renderKpiPanel("vitals-kpi");
    }
    // a11y focus management for the two non-native dialogs (palette, task manager)
    // -- the native <dialog>.showModal() modals trap focus implicitly (OO-D13-001).
    function _focusables(el) {
      if (!el) return [];
      return [...el.querySelectorAll(
        'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),'
        + 'textarea:not([disabled]),[tabindex]:not([tabindex="-1"])'
      )].filter(n => n.offsetParent !== null || n === document.activeElement);
    }
    function _trapTab(el, e) {
      if (e.key !== "Tab") return;
      const f = _focusables(el);
      if (!f.length) { e.preventDefault(); return; }  // keep focus inside even when empty
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
    function toggleVitals() {
      const pop = $("vitals-pop"); if (!pop) return;
      _vitalsOpen = !_vitalsOpen;
      pop.hidden = !_vitalsOpen;
      const chip = $("activity"); if (chip) chip.setAttribute("aria-expanded", String(_vitalsOpen));
      if (_vitalsOpen) {
        _vitalsPrev = null;
        _vitalsPrevFocus = document.activeElement;  // restore on close
        const f = _focusables(pop); if (f.length) setTimeout(() => f[0].focus(), 30);
      } else if (_vitalsPrevFocus && _vitalsPrevFocus.focus) {
        try { _vitalsPrevFocus.focus(); } catch (_) { /* opener gone */ }
      }
      _ensureVitalsPoll();
    }
    // The task manager opens in its OWN browser tab (maintainer 2026-06-18) so it
    // can stay parked on the desktop while the user works in the app. A NAMED
    // window target ("oo-tasks") means re-clicking FOCUSES the existing tab
    // instead of piling up duplicates. The standalone /tasks page polls the same
    // /api/jobs · /api/scheduler · /api/system endpoints (no in-app popover state).
    function openTaskManager() {
      const w = window.open("/tasks", "oo-tasks");
      if (w && w.focus) { try { w.focus(); } catch (_) { /* popup blocked / cross-tab */ } }
    }
    // A full-screen terminal overlay that REPLACES the UI when the app stops
    // (shutdown or uninstall) — so the user can't keep clicking dead tabs against a
    // server that's gone (maintainer 2026-06-21). It also attempts window.close():
    // browsers only let a script close a script-opened tab, so this is best-effort —
    // the overlay is the reliable end-state + tells the user to close the tab.
    function _terminalOverlay(message, { tryClose = false } = {}) {
      let o = document.getElementById("oo-terminal-overlay");
      if (!o) { o = document.createElement("div"); o.id = "oo-terminal-overlay"; document.body.appendChild(o); }
      o.style.cssText = "position:fixed;inset:0;z-index:99999;display:flex;align-items:center;"
        + "justify-content:center;text-align:center;padding:24px;font-size:18px;line-height:1.5;"
        + "background:var(--bg,#111);color:var(--fg,#eee)";
      o.textContent = message;
      if (tryClose) {
        // Give the message a moment, then try to close (works only if scriptable).
        setTimeout(() => { try { window.close(); } catch (e) { /* not scriptable */ } }, 1200);
      }
    }
    // Shut the app down from the GUI (a visual equivalent of Ctrl-C; maintainer
    // 2026-06-21). Confirms first, then stops the server process — NOT uninstall,
    // NOT panic: the data directory, corpus and keys are untouched.
    async function appShutdown() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Shut down the app? The server will stop and you'll need to relaunch it. Your data is untouched.")))
        return;
      try {
        const r = await api("/api/system/shutdown", {method: "POST", body: JSON.stringify({confirm: true})});
        if (r && r.wiping) {  // row 1358: this page stays, for the wipe's own answer
          toast(t("The emergency wipe is still erasing. The app closes when it has finished."), "warn");
          return;
        }
      } catch (e) { /* the server may drop the connection as it exits — expected */ }
      _terminalOverlay(t("The app is shutting down — you can close this tab."), {tryClose: true});
    }
    // Esc closes the task manager; Tab is trapped inside it (OO-D13-001).
    function vitalsKey(e) {
      if (e.key === "Escape") { e.preventDefault(); if (_vitalsOpen) toggleVitals(); return; }
      if (_vitalsOpen) _trapTab($("vitals-pop"), e);
    }

    // Backpressure: A1's heavy-load guard returns 429 + Retry-After when the server is
    // saturated (a spike of heavy analytics), and the slowapi rate limiter can too. A 429
    // means the request was REFUSED before doing any work, so a bounded retry that honours
    // Retry-After is safe for GET and POST alike — it reads as the app protecting itself,
    // never as breakage. After the retries are spent the caller sees the honest error.
    const _API_MAX_RETRIES = 4;
    // S3.4 (c): a POLLED call retries a 429 ONCE, not four times. A background
    // refresh that spends five attempts is adding load to a server that just said
    // it has none to spare, and it will be asked again in a few seconds anyway --
    // whereas a user action has nobody to re-ask it. Callers mark themselves with
    // {polled: true}; nothing else changes.
    const _API_MAX_RETRIES_POLLED = 1;
    const _API_RETRY_MAX_MS = 8000;
    let _busyNoticeAt = 0;
    function _noteBusyRetry() {
      const now = Date.now();
      if (now - _busyNoticeAt < 8000) return;  // one notice per burst — never a toast storm
      _busyNoticeAt = now;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      toast(t("The app is busy — retrying shortly…"), "warn");
    }

    // ---- S3.4 (b): the client half of "both ends under load" ------------------ //
    //
    // The server publishes what it can see of its own load, but the backoff is
    // driven by what the CLIENT observed -- the 429s and 503s it was actually
    // served -- because a server too loaded to answer cannot tell anyone it is
    // loaded. Routing the backoff through the server's payload would make it fail
    // exactly when it is needed.
    //
    // The multiplier is a STEP ladder, not a continuous curve: each refusal within
    // the window doubles the poll interval to a ceiling of 8x, and it decays to 1x
    // on its own once the refusals stop. 8x is a bound, not a guess about recovery
    // time -- at 8x a 15 s Home poll is 2 minutes, which is as far as a live view
    // can drift and still be called live.
    const _LOAD_WINDOW_MS = 60000;   // refusals older than this no longer count
    const _LOAD_MAX_FACTOR = 8;
    let _loadRefusals = [];          // epochs of the refusals seen in the window
    let _loadBannerFactor = 0;       // the factor the banner last named
    function _noteServerBusy() {
      const now = Date.now();
      _loadRefusals.push(now);
      _loadRefusals = _loadRefusals.filter((t) => now - t < _LOAD_WINDOW_MS);
    }
    function _loadFactor() {
      const now = Date.now();
      _loadRefusals = _loadRefusals.filter((t) => now - t < _LOAD_WINDOW_MS);
      const n = _loadRefusals.length;
      if (!n) return 1;
      return Math.min(_LOAD_MAX_FACTOR, Math.pow(2, Math.min(n, 3)));
    }
    // ONE banner, named for the cadence it is announcing, and only when the
    // cadence actually CHANGES -- a message repeated every tick is a toast storm
    // with extra steps, and a message that never updates leaves the user reading a
    // stale claim about how often the page refreshes.
    function _noteLoadCadence(intervalMs) {
      const factor = _loadFactor();
      if (factor === _loadBannerFactor) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const prev = _loadBannerFactor;
      _loadBannerFactor = factor;
      if (factor > 1) {
        toast(
          _tfn("The server is busy — refreshing every {s}s until it recovers.",
            { s: String(Math.round(intervalMs / 1000)) }),
          "warn");
      } else if (prev > 1) {
        toast(t("The server recovered — refreshing at the usual rate again."), "ok");
      }
    }
    function _loadState() {   // for the node harness and diagnostics; no score
      return {factor: _loadFactor(), refusals: _loadRefusals.length,
              window_ms: _LOAD_WINDOW_MS, max_factor: _LOAD_MAX_FACTOR};
    }
    function _resetLoadState() { _loadRefusals = []; _loadBannerFactor = 0; }
    // ins-convergence-window-cap-mismatch (P1, the api() half): a FastAPI/Pydantic
    // 422 response body's `detail` is an ARRAY of {type, loc, msg} objects, which
    // Error() string-coerces into the useless "[object Object],[object Object]" --
    // this is the SHARED error path for essentially every call made through api(),
    // so the fix applies everywhere a validation error can surface, not just the
    // endpoint the finding was reported against. A plain string `detail` (or none)
    // renders BYTE-IDENTICALLY to before -- only the Array case changes.
    // AMENDED 2026-07-29 (skeptic finding, same shared-path reasoning): a `detail`
    // can also be a PLAIN OBJECT. POST /api/llm/vllm/install returns one so the
    // frontend can tell an acknowledgeable warning from a hard refusal -- and a
    // bare object hits `msg = d`, which is truthy, so the old code returned the
    // OBJECT and `new Error(obj).message` rendered "[object Object]": the exact
    // string this helper exists to abolish, re-entered through the sibling case.
    // Prefer the object's own `error`/`detail`/`msg` prose; JSON.stringify only as
    // a last resort so a shape we did not anticipate is still readable.
    // AMENDED 2026-09-27 (click-through S1): about twenty callers pass ONE argument, a
    // caught Error, as `_apiErrorMessage(e)`. An Error that api() raised carries
    // `.detail`; one a caller built itself around fetch(), or one api() raised for a
    // body with no `detail` (a plain-text 500), does not -- and then `res.status` threw
    // a TypeError INSIDE the catch block, so the refusal never reached the screen and
    // the "Merging…" line beside the button stayed forever. With no response to read,
    // the Error's own message is the answer.
    function _apiErrorMessage(data, res) {
      const d = data && data.detail;
      let msg;
      if (Array.isArray(d)) {
        msg = d.map((item) => (item && typeof item === "object" && item.msg) ? item.msg : JSON.stringify(item)).join("; ");
      } else if (d && typeof d === "object") {
        msg = d.error || d.detail || d.msg || JSON.stringify(d);
        // R1046 (row 1090): a refusal the server marks as a translation key is shown in the reader's language.
        if (d.i18n && typeof msg === "string" && window.OOI18N && OOI18N.t) msg = OOI18N.t(msg);
      } else {
        msg = d;
      }
      // Row 1217: the refusal of an action sent without the app's token (marked by its own answer header) is one of
      // ooServerText's whole sentences, so the reader sees it in their language.
      if (typeof msg === "string" && res && res.headers && typeof res.headers.get === "function"
          && res.headers.get("X-OO-Action-Token-Refused") && typeof ooServerText === "function") msg = ooServerText(msg);
      if (msg) return msg;
      return res ? (res.status + " " + res.statusText) : ((data && data.message) || String(data || ""));
    }
    // ------------------------------------------------------------------ //
    //  Is the server actually there? (field report 2026-08-07, item 4)     //
    // ------------------------------------------------------------------ //
    // loadHealth() runs ONCE, at boot, so the green "healthy" pill was a
    // boot-time paint that could never go red: the app could be dead and the
    // chrome would still say healthy. A dedicated health poll is the wrong
    // repair -- this app already carries a measured polling-storm lesson
    // (~10k status polls in one 2h session) -- and it is unnecessary, because
    // every request the UI makes is already evidence.
    //
    // THE DISTINCTION THAT MAKES THIS HONEST: a rejected fetch means the
    // server did not answer. An HTTP error status means it answered, and said
    // no -- which is a working server, so it must NOT paint the app as down.
    // api() is the one chokepoint every call goes through, so recording the
    // outcome there costs nothing and cannot miss a caller.
    const _DOWN_STRIKES = 3;      // consecutive unanswered calls before the crash screen
    let _downStreak = 0;
    let _lastReachableAt = Date.now();
    let _serverDown = false;
    function _noteReachable(ok) {
      if (ok) {
        _downStreak = 0;
        _lastReachableAt = Date.now();
        if (_serverDown) { _serverDown = false; _paintCrashScreen(); }
        _paintHealth(true);
        return;
      }
      _downStreak++;
      _paintHealth(false);
      // One blip is a blip. Only a run of unanswered calls is an outage -- and
      // the screen below states what was observed, never a diagnosis of why.
      if (_downStreak >= _DOWN_STRIKES && !_serverDown) {
        _serverDown = true;
        _paintCrashScreen();
      }
    }
    function _paintHealth(ok) {
      const el = $("health"); if (!el) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Held (row 367): the word follows a language switch until the next reading draws it again. The hold marks the
      // pill, so the walker no longer reaches its hover: the render writes it.
      ooLiveHtml(el, () => { el.title = t("Backend status"); return (ok
        ? '<span class="dot ok"></span> ' + esc(t("healthy"))
        : '<span class="dot err"></span> ' + esc(t("not responding"))); });
    }

    // The honest crash screen (maintainer rulings 17-19, 2026-08-07).
    //
    // RULING 19 IS "NO AUTO-RESTART -- honesty first", and it shapes everything
    // here. This screen does not reload, does not retry in the background, and
    // does not reconnect and carry on as if nothing happened. It says what was
    // OBSERVED -- calls stopped being answered, and when the last one was -- and
    // leaves every action to the reader.
    //
    // It also refuses to diagnose. From the browser, "crashed", "killed",
    // "shutting down" and "the machine went to sleep" are indistinguishable:
    // all four are just silence. Naming one would be a fabricated cause on the
    // screen a reader trusts most, so the wording stays at what is known.
    //
    // THE RUN-JOURNAL LINK IS CONDITIONAL, and that is the point rather than a
    // limitation: the journal lives behind /api/diagnostics/run-journal, so if
    // the server is not answering, that download cannot work either. Offering
    // the button anyway would be a control that fabricates a capability. It
    // appears only once the server answers again, and until then the screen
    // says plainly why it is absent.
    // Each of these is ONE literal, deliberately: t() resolves a concatenation fine at
    // runtime, but the i18n audit's scan sees only the first fragment -- so a fully
    // keyed sentence would still be counted as untranslatable, and the gate would be
    // measuring something other than what ships. Hoisted rather than inlined only
    // because they are too long for the call site.
    const _CRASH_WHAT = "Requests to the local server are going unanswered. This page is still here, but it is showing you the last data it received, which may now be out of date.";
    const _CRASH_UNKNOWN = "What happened is not known from here: a stopped server, a crash and a sleeping machine look identical to this page. Nothing has been restarted for you.";
    const _CRASH_CORPUS = "Your corpus is on disk and is not affected by this. Relaunch the app the way you normally start it.";

    function _paintCrashScreen() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let o = document.getElementById("oo-crash-screen");
      if (!_serverDown) { if (o) o.remove(); return; }
      if (!o) {
        o = document.createElement("div");
        o.id = "oo-crash-screen";
        o.setAttribute("role", "alertdialog");
        o.setAttribute("aria-modal", "true");
        document.body.appendChild(o);
      }
      const secs = Math.max(0, Math.round((Date.now() - _lastReachableAt) / 1000));
      // The frame is drawn once; every word in it is held (row 367), so a language switch while the screen is up
      // redraws the words and keeps the button and its listener. The marker keeps the walker off them.
      o.setAttribute("data-i18n-dyn", "");
      o.innerHTML =
        '<div class="crash-box">'
        + '<h2 id="crash-title"></h2>'
        + '<p id="crash-what"></p>'
        + '<p class="card-caveat" id="crash-unknown"></p>'
        + '<p class="muted" id="crash-since"></p>'
        + '<div class="crash-actions">'
        + '<button id="crash-retry"></button>'
        + '<span id="crash-journal"></span>'
        + '</div>'
        + '<p class="hint" id="crash-corpus"></p>'
        + '</div>';
      ooLive($("crash-title"), () => t("The app stopped answering"));
      ooLive($("crash-what"), () => t(_CRASH_WHAT));
      ooLive($("crash-unknown"), () => t(_CRASH_UNKNOWN));
      ooLive($("crash-corpus"), () => t(_CRASH_CORPUS));
      // tf() so the number is DATA interpolated into a keyable frame, never a
      // sentence built by concatenation (the composite-string i18n rule).
      // Each held line reads the state below when drawn, so a switch shows the state it is in.
      let still = false, checking = false;   // the retry found it still down / a retry is in flight
      const since = $("crash-since");
      const sinceText = () => (still ? t("Still not answering.")
        : (window.OOI18N && OOI18N.tf) ? OOI18N.tf("Last answered {seconds}s ago.", {seconds: secs})
          : "Last answered " + secs + "s ago.");
      if (since) ooLive(since, sinceText);
      const btn = $("crash-retry");
      if (btn) {
        const btnText = () => t(checking ? "Checking…" : "Check again");
        ooLive(btn, btnText);
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          checking = true; ooLive(btn, btnText);
          try {
            await api("/api/health");   // success clears _serverDown via _noteReachable
          } catch (e) {
            btn.disabled = false;
            checking = false; ooLive(btn, btnText);
            still = true; if (since) ooLive(since, sinceText);
          }
        });
      }
      // Only reachable-again offers the journal, because only then can it load.
      const jslot = $("crash-journal");
      if (jslot) {
        ooLiveHtml(jslot, () => '<span class="hint">'
          + esc(t("The run journal cannot be downloaded while the server is not answering."))
          + '</span>');
      }
    }

    async function api(path, opts={}) {
      // `polled` is OURS, not fetch's: pull it out before the rest is spread into
      // the request init, so a background refresh can ask for the shorter retry
      // budget without a stray property riding along on the wire.
      // `conditional` is ours too (row 792): a holder object {path, etag, text} the caller keeps
      // between calls. When it holds a tag for this very path the request carries it in
      // If-None-Match, and a 304 hands back the answer the holder already has, parsed afresh
      // from its text so no caller is handed an object an earlier caller may have changed; a
      // 200 refills the holder (no ETag on the answer empties the tag).
      const {polled, conditional, ...init} = opts;
      // a copy taken when the request is sent: the holder may be refilled by another call while this one is in flight
      const _cond = (conditional && conditional.etag && conditional.path === path) ? {etag: conditional.etag, text: conditional.text} : null;
      const kwView = OO_KW_VIEW_RE.test(path);
      // Row 546 (R879 (3)): while the window is open nothing refreshes a keyword view on its own.
      if (kwView && polled && _ooKwWindowSeenOpen) throw ooNotReadError({}, true);
      const maxRetries = (kwView && _ooKwWindowSeenOpen) ? 0 : (polled ? _API_MAX_RETRIES_POLLED : _API_MAX_RETRIES);
      _bumpInflight(1);
      try {
        for (let attempt = 0; ; attempt++) {
          let res;
          try {
            res = await fetch(path, {
              headers: _cond ? {"Content-Type": "application/json", "If-None-Match": _cond.etag}
                             : {"Content-Type": "application/json"}, ...init,
            });
          } catch (netErr) {
            // The fetch itself failed: no response at all. This is the only
            // shape that means "the server is not there".
            _noteReachable(false);
            throw netErr;
          }
          _noteReachable(true);  // it answered -- an error STATUS is still an answer
          if (_cond && res.status === 304) {  // unchanged: the held answer stands
            try { return _cond.text ? JSON.parse(_cond.text) : null; } catch (_e) { return _cond.text; }
          }
          // The server's OWN stated wait, when it sent one. Carried to the throw
          // below so a caller can say WHEN. Null unless the server actually sent one
          // -- never a guess.
          let retryAfterSeconds = null;
          // Every refusal counts toward the poll backoff, including the ones a
          // retry goes on to absorb: the server said "not now" whether or not the
          // next attempt succeeded, and a backoff that only saw the FINAL failure
          // would not slow down until the retries had already spent the load.
          if (res.status === 429 || res.status === 503) _noteServerBusy();
          // Read the server's stated wait for ANY 429, before deciding what to do
          // with it -- so a refusal that arrives with the retry budget already spent
          // still carries the number to the caller instead of dropping it.
          if (res.status === 429) {
            const _ra = parseFloat(res.headers.get("Retry-After"));
            if (isFinite(_ra) && _ra >= 0) retryAfterSeconds = _ra;
          }
          if (res.status === 429 && attempt < maxRetries) {
            // 429 = refused before work, so re-issuing is safe -- BUT only when the
            // server told us how long a refusal like this lasts. A `Retry-After` is
            // that signal: it means a short-lived refusal (load-shed, a burst
            // limiter) that will plausibly have cleared by the time we wait it out.
            // Its ABSENCE can mean something else entirely: /api/articles' 429 is a
            // 100/hour QUOTA, and guessing a wait + retrying anyway spends the very
            // budget that is already exhausted -- up to _API_MAX_RETRIES=4 extra
            // requests for one click, against a budget measured in single digits.
            //
            // AMENDED 2026-09-09, because the reasoning above outgrew its own test.
            // It keyed the distinction on Retry-After's PRESENCE, which worked only
            // while the quota limiter happened to send none. The audit's finding (c)
            // fix made the rate-limiter answer with a real Retry-After -- correctly,
            // a client cannot back off without one -- and that ALONE would have
            // turned every exhausted-quota refusal into four more requests against
            // the exhausted quota plus up to 32 s of silent waiting before the user
            // was told anything. Measured, not reasoned: a 429 carrying
            // `Retry-After: 120` left the Search tab showing its previous results,
            // unchanged, for the whole retry budget.
            //
            // So key it on what actually separates the two cases: HOW LONG the
            // server says to wait. A short wait is a burst/load-shed refusal that
            // will have cleared (heavy.py and insights.py both say 2 s) and is worth
            // sleeping through. A wait longer than our own retry budget is a QUOTA,
            // and re-issuing into it spends the thing that is already spent. Then we
            // fall through with the number attached, so the caller can say WHEN
            // rather than guess -- the honest refusal the comment above always
            // wanted, now available to a surface that wants to render it.
            if (retryAfterSeconds != null) {
              if (retryAfterSeconds * 1000 <= _API_RETRY_MAX_MS) {
                _noteBusyRetry();
                await new Promise((r) => setTimeout(r, retryAfterSeconds * 1000));
                continue;
              }
              // Too long to wait out: fall through and report it instead.
            }
          }
          const text = await res.text();
          // A response can be unreadable in a way distinct from "the server said
          // there is nothing here": when the Content-Type DECLARES json and the
          // body still fails to parse, `data` used to become the raw string with
          // `res.ok` true, so `data.cards` / `data.total` silently read `undefined`
          // and every caller's `|| []` / falsy check rendered the honest-looking
          // EMPTY state for a real corpus (audit §4.2 -- 453 articles read back as
          // "your library is empty"). Throw instead, marked so a caller can tell
          // "read failed" apart from any other refusal. A legitimate non-JSON body
          // (a binary download, plain text) never declares application/json, so it
          // is untouched -- this only fires when the server itself claimed JSON.
          const ctype = (res.headers.get("Content-Type") || "").toLowerCase();
          const declaresJson = ctype.indexOf("application/json") !== -1;
          let data;
          try { data = text ? JSON.parse(text) : null; } catch (parseErr) {
            if (declaresJson) {
              const err = new Error(
                "The server's answer could not be read (invalid JSON, " + res.status + " " + res.statusText + ").");
              err.parseFailure = true;
              err.status = res.status;
              throw err;
            }
            data = text;
          }
          if (res.status === 503 && data && data.locked) { location.replace("/unlock"); throw new Error(data.detail); }
          if (kwView && res.status === 503 && data && data.detail && data.detail.not_read === true) {
            _ooKwSeen(path, true);
            throw ooNotReadError(data.detail.rebuilding);
          }
          if (kwView && res.ok && data && typeof data === "object") _ooKwSeen(path, data.rebuilding);
          if (!res.ok) {
            // ADDITIVE (2026-07-29): the message is unchanged; the STRUCTURED detail
            // and status ride along so a caller that can act on a machine-readable
            // refusal (e.g. an acknowledgeable vLLM-install 409) is not forced to
            // re-parse prose. Every existing `catch (e) { ... e.message }` is
            // byte-identical.
            const err = new Error(_apiErrorMessage(data, res));
            err.status = res.status;
            err.detail = data && data.detail;
            // The server's OWN stated wait, when it sent one and it was too long to
            // sleep through. A surface can turn this into "try again after 14:32";
            // its absence means we genuinely do not know, and a caller must say only
            // "later" rather than invent a countdown.
            if (retryAfterSeconds != null) err.retryAfter = retryAfterSeconds;
            throw err;
          }
          if (conditional) {
            conditional.path = path;
            conditional.etag = res.headers.get("ETag") || null;
            conditional.text = text;
          }
          return data;
        }
      } finally { _bumpInflight(-1); }
    }

    // Poll a background-job status endpoint to a terminal state and hand back the
    // FINAL status. The heavy button actions (governments load / enrich source types /
    // keyword-tag backfill) now return {started, job:{...}} and finish in a daemon
    // thread — so a caller must poll ``.../status`` instead of parsing the immediate
    // response, or it reports the empty start-state as a false result (the #595/A2
    // contract break: "Loaded 0 figures." / "Typed 0 of 0" / "Tagged undefined"). The
    // job status shape is src/jobs/background.py:BackgroundJob.status() —
    // {state: idle|running|done|cancelled|error, done, total, detail, progress,
    //  error, result, ...}. Returns the last status on timeout (never hangs forever) —
    //  marked `timedOut: true` so a caller can tell "we stopped WATCHING" apart from
    //  "the job finished": a non-terminal status carries the empty/partial start-state
    //  tallies, and toasting those as a result would fabricate a completion ("Loaded 0
    //  figures." for a job still running). Use _jobStillRunning(st) at the call site.
    async function pollJobStatus(statusUrl, opts = {}) {
      const intervalMs = opts.intervalMs || 1500;
      const maxMs = opts.maxMs || 1800000;  // 30 min: enrich-source-types can run ~8 min
      const onProgress = opts.onProgress;
      const t0 = Date.now();
      let last = null;
      while (true) {
        last = await api(statusUrl);
        if (onProgress) { try { onProgress(last); } catch (e) {} }
        const st = last && last.state;
        if (st === "done" || st === "error" || st === "cancelled" || st === "idle") return last;
        if (Date.now() - t0 > maxMs) {
          // Give up POLLING, not the job: it keeps running server-side.
          if (last && typeof last === "object") last.timedOut = true;
          return last;
        }
        await new Promise((r) => setTimeout(r, intervalMs));
      }
    }

    // True when a pollJobStatus result means the job has NOT reached a terminal state
    // (we stopped watching, it is still running). Callers must report that honestly
    // instead of reading st.result — the not-yet-final tallies read as "0".
    function _jobStillRunning(st) {
      return !!st && (st.timedOut === true || st.state === "running");
    }

    // ===================================================================== //
    //  SHELL "0.05": navigation, customization, command palette, docs, home //
    //  Built on top of the existing (tested) feature functions below — this  //
    //  layer only changes what the user sees, not how the data works.        //
    // ===================================================================== //

    // The menu, as the user thinks of it (id ↔ human label ↔ intention group).
