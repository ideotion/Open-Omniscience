/*
 * Open Omniscience — i18n engine. GPL-3.0-or-later.
 *
 * Dependency-free, offline: translations are local JSON (locales/<code>.json),
 * keyed by the *English UI string* so the existing interface can be translated
 * without tagging every element. English is the canonical source; any string with
 * no translation falls back to English — so a partial (stub) locale never breaks
 * the UI. Only chrome is translated; data (article titles, source names, counts)
 * is left untouched (a data string only changes if it happens to exactly equal a
 * known UI key — rare, and harmless).
 *
 * Integration (Phase 2): include this script, and add a language picker
 *   <select id="oo-lang-select"> … </select>
 * anywhere — it is auto-wired. Dynamically-rendered chrome (command palette,
 * customize drawer, home cards) is picked up automatically by a debounced
 * MutationObserver, so no apply() calls need to be sprinkled through the app.
 */
(function () {
  "use strict";
  const KEY = "oo.lang";
  const SELECT_ID = "oo-lang-select";
  const ATTRS = ["placeholder", "title", "aria-label"];
  const SKIP = /^(SCRIPT|STYLE|TEXTAREA|CODE|PRE)$/;
  let map = {};                 // English string -> translation (active language)
  let meta = {};                // _meta of the active locale
  const origText = new WeakMap(); // textNode  -> original (English) value
  const origAttr = new WeakMap(); // element   -> { attr: original value }
  let observer = null, pending = false;

  // Translate only when the trimmed text exactly matches a known key
  // (preserving surrounding whitespace). Internal whitespace is normalised for the
  // lookup, so a multi-line HTML paragraph matches a clean single-line JSON key (and
  // markup indentation/wrapping need not be mirrored in the locale files).
  // Unknown strings pass through (English).
  function tr(s) {
    if (!s) return s;
    const lead = s.match(/^\s*/)[0];
    const trail = s.match(/\s*$/)[0];
    const core = s.slice(lead.length, s.length - trail.length);
    if (!core) return s;
    const k = core.replace(/\s+/g, " ");   // normalise internal whitespace for matching
    if (map[k] == null) return s;
    const forms = pluralForms(map[k]);
    return lead + (forms ? pluralFallback(forms) : map[k]) + trail;
  }

  function doText(n) {
    if (!n.nodeValue || !n.nodeValue.trim()) return;
    const p = n.parentNode; if (p && SKIP.test(p.nodeName)) return;
    // home-i18n-mixed-language-glance (P1): a container marked data-i18n-dyn owns
    // its own text (it renders itself, in the active language, via direct t()
    // calls -- e.g. #home-stats/#home-tier/#home-status). The walker must NEVER
    // touch or cache text inside one: doing so would cache that already-
    // TRANSLATED string as "the original English" on first sight (origText below
    // is first-seen-wins), permanently poisoning every future lookup for that
    // node under every OTHER language -- a node stays frozen in whichever
    // language it happened to render in first, exactly like the attribute-level
    // opt-out just above this function.
    // Row 326: DATA is never looked up. The walker matches a text node against every key, so a corpus keyword whose
    // text happens to equal a key ("content", "person", "delete") would be shown translated -- the app altering the
    // user's data on screen. An element marked with the standard translate="no" (which also tells a browser's own
    // translator to leave it) holds data, and nothing inside it is touched. One ancestor walk for both opt-outs.
    if (p && p.closest && p.closest('[data-i18n-dyn],[translate="no"]')) return;
    let o = origText.get(n);
    if (o === undefined) { o = n.nodeValue; origText.set(n, o); }  // first sight = English
    const t = tr(o);
    if (n.nodeValue !== t) n.nodeValue = t;
  }
  function doAttrs(el) {
    // Opt-out for JS-managed (state-dependent) attributes: an element marked
    // data-i18n-dyn owns its own attribute text and translates it itself via t()
    // (e.g. the airplane button's title flips with online/offline state). Without
    // this, the first-seen-English cache below would revert the dynamic value on the
    // next pass (field test 2026-06-19 #5).
    //
    // An ANCESTOR's marker counts too, exactly as doText above honours one. Checking
    // only the element itself let a node inside a dyn container (Home's #home-tier in
    // .home-glance) have its self-translated title cached as "the English" on first
    // sight and put back on every later pass, so the hover stayed in the language that
    // painted it first (2026-09-27 re-walk T-2). `closest` includes the element itself.
    // Audited when this changed: no static title, placeholder or aria-label sits inside
    // a dyn container; everything inside one is written through t() by its renderer.
    // Row 326: translate="no" marks data, as in doText above; one ancestor walk for both opt-outs.
    if (el.closest ? el.closest('[data-i18n-dyn],[translate="no"]') : (el.hasAttribute && el.hasAttribute("data-i18n-dyn"))) return;
    let store = origAttr.get(el);
    for (const a of ATTRS) {
      if (!el.hasAttribute(a)) continue;
      if (!store) { store = {}; origAttr.set(el, store); }
      if (store[a] === undefined) store[a] = el.getAttribute(a);
      const t = tr(store[a]);
      if (el.getAttribute(a) !== t) el.setAttribute(a, t);
    }
  }

  // Idempotent: records each node's original English once, always translates
  // from that original — so it can run any number of times (incl. switching
  // languages, or restoring English with an empty map) without corrupting text.
  function apply(root) {
    root = root || document.body; if (!root) return;
    // Records the walker has not seen yet are kept: disconnect() would drop them (a root walk from elsewhere,
    // e.g. ooLiveHtml letting a host go, must not lose a change made elsewhere in the same task).
    if (observer) { if (observer.takeRecords().length) schedule(); observer.disconnect(); }
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let n; while ((n = w.nextNode())) doText(n);
    if (root.querySelectorAll) root.querySelectorAll("[" + ATTRS.join("],[") + "]").forEach(doAttrs);
    if (observer && document.body) observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  function schedule() { if (pending) return; pending = true; setTimeout(() => { pending = false; apply(); }, 120); }

  function _enPluralsArrived() {
    if (current() !== "en" || !Object.keys(enPl).length) return;
    try { document.dispatchEvent(new CustomEvent("oo:langchange", { detail: { lang: "en", boot: true } })); }
    catch (_e) { /* CustomEvent unsupported -> the next render reads them */ }
  }
  async function loadEnPlurals() {
    try {
      const r = await fetch("/static/en-plurals.json");
      setEnPlurals(r.ok ? await r.json() : {});
    } catch (e) { setEnPlurals({}); }
  }
  async function load(code) {
    try {
      const r = await fetch("/static/locales/" + encodeURIComponent(code) + ".json");
      const d = r.ok ? await r.json() : {};
      meta = d._meta || {};
      map = {}; for (const k in d) if (k !== "_meta") map[k] = d[k];
    } catch (e) { map = {}; meta = {}; }
  }
  function setDir() { document.documentElement.dir = meta.dir === "rtl" ? "rtl" : "ltr"; }

  async function setLang(code) {
    localStorage.setItem(KEY, code);
    document.documentElement.lang = code;
    if (code === "en") { map = {}; meta = {}; await loadEnPlurals(); } else { await load(code); }
    setDir();
    apply();
    // Notify surfaces whose text is derived at RENDER time and so cannot be reached by
    // the string-matching DOM walker above — e.g. CLDR country/continent names on the
    // map and the sources table (field test 2026-06-19 #16: names only updated on a full
    // page refresh). Those listeners re-render in the new locale.
    try { document.dispatchEvent(new CustomEvent("oo:langchange", { detail: { lang: code } })); }
    catch (_e) { /* CustomEvent unsupported -> the page-refresh fallback still works */ }
    const sel = document.getElementById(SELECT_ID);
    if (sel && sel.value !== code) sel.value = code;
  }
  function current() { return localStorage.getItem(KEY) || "en"; }

  // BOOT READINESS, added 2026-09-09 from a measured defect. `setLang()` dispatches
  // `oo:langchange`, and several render-once surfaces rely on that event to re-derive
  // text the DOM walker cannot reach. `init()` dispatches NOTHING -- so a surface that
  // renders during boot, before `await load(c)` below has resolved, freezes in English
  // with no event to repair it. That is a RACE, which is worse than a plain bug: it
  // reproduces only when the surface's own fetch beats the locale fetch. Measured at
  // fr: Home's stats read-failure line rendered English, and a forced `OOI18N.apply()`
  // could not fix it because it sits inside a `[data-i18n-dyn]` subtree the walker is
  // required to skip.
  //
  // A promise rather than another event, deliberately: a late subscriber to an event
  // that already fired hears nothing, which is the same race one layer up. `ready`
  // resolves for whoever asks, whenever they ask.
  let _markReady;
  const ready = new Promise((res) => { _markReady = res; });

  async function init() {
    const c = current();
    document.documentElement.lang = c;
    // English does NOT wait for its plural values (row 510): first paint is never delayed by them, and until they
    // arrive tf() reads exactly as before. When they arrive, the boot event below is sent for English too, so a
    // surface drawn before them ("1 more ... convergences") repaints in the right form.
    if (c && c !== "en") { await load(c); setDir(); } else { loadEnPlurals().then(_enPluralsArrived); }
    const sel = document.getElementById(SELECT_ID);
    if (sel) { sel.value = c; sel.addEventListener("change", () => setLang(sel.value)); }
    if ("MutationObserver" in window) observer = new MutationObserver(schedule);
    apply();  // also connects the observer
    _markReady(c);   // the locale map is loaded and applied; render-once surfaces may repaint
    // THE SAME EVENT A SWITCH SENDS, ONCE, FOR THE BOOT LOCALE (2026-09-27 re-walk, M2/M9).
    // `ready` repairs only the surfaces that remembered to await it; the keyword labels,
    // the Home trending row and the Lead cards did not, so a reload whose data beat the
    // locale file kept "in russe" and "Trending now:" until the next switch. Every such
    // surface is already registered with the `oo:langchange` handler, each guarded on
    // having been drawn, so one dispatch here repairs whichever of them lost the race
    // and costs nothing for the ones not drawn yet. English has no map to wait for.
    if (c && c !== "en") {
      try { document.dispatchEvent(new CustomEvent("oo:langchange", { detail: { lang: c, boot: true } })); }
      catch (_e) { /* CustomEvent unsupported -> a reload still renders in the saved locale */ }
    }
  }

  // t(): string-level lookup for JS-built text (confirm dialogs, toasts) that
  // the DOM observer cannot reach. Same fallback rule: unknown -> English.
  function t(s) {
    if (map[s] == null) return s;
    const forms = pluralForms(map[s]);
    return forms ? pluralFallback(forms) : map[s];
  }

  // tf(): COMPOSITE / interpolated lookup. The KEY is a fixed TEMPLATE with
  // {named} placeholders (a keyable string), and the VALUES are DATA (counts,
  // terms, dates) left untranslated. This is what makes a dynamic, value-bearing
  // string translatable at all: a row like "3 of 10 articles" can never match a
  // static key, but the fixed template "{done} of {total} articles" can be keyed
  // ×12 and the numbers substituted after translation. So the FRAME translates and
  // the DATA does not (the same discipline as translating chrome but never data).
  // Unknown template -> the English template (fallback). A placeholder with no
  // matching var is LEFT VERBATIM (never blanked) so a template/vars mismatch is
  // visible, not silently dropped. Used by JS-built rows and by server-emitted card
  // titles ({title_i18n, title_vars}) whose data (the keyword term) must not translate.
  // >>> PLURAL FORMS (2026-11-14). Node suites take this block whole, between the two marker
  // lines (tests/i18n_engine_node.js), so keep every plural helper inside it.
  //
  // A translation may hold one form per CLDR plural category, each opened by a marker:
  // "[one]{n} источник[few]{n} источника[many]{n} источников[other]{n} источника". The KEY
  // stays the one English template, so the locale files keep one key per string. The number
  // that chooses is `n`, else `count`, else the key's FIRST placeholder, and the choice is the
  // browser's own Intl.PluralRules for the app language (offline, no egress). A value without
  // markers is unchanged, so every existing translation reads exactly as before.
  //
  // WITH NO NUMBER (t(), the DOM walker, a var that is not a number) the form is the one the
  // language uses for 5: the plain plural of a whole count ("источников", "مصادر", "sources").
  // [other] is not that form everywhere: in Russian it is the FRACTION form ("1.5 источника"),
  // which reads wrong beside any whole number.
  //
  // tf(t(KEY), vars), the pattern some panels use so a scanner sees the key, still chooses:
  // the no-number form t() returned is looked up back to its key (pluralRev).
  const PLURAL_MARK = /\[(zero|one|two|few|many|other)\]/g;
  // Grouping spaces fmtNum writes ("12\u202f345") and the bidi isolates and marks a count is
  // wrapped in for an RTL page ("\u2068+120\u2069") are not part of the number.
  const PLURAL_STRIP = /[\s\u00a0\u202f\u2066-\u2069\u200e\u200f\u061c]/g;
  let _plRevFor = null, _plRev = {};
  function pluralForms(v) {
    if (typeof v !== "string" || v.charAt(0) !== "[") return null;
    const parts = v.split(PLURAL_MARK);
    if (parts[0] !== "" || parts.length < 3) return null;
    const forms = {};
    for (let i = 1; i < parts.length; i += 2) forms[parts[i]] = parts[i + 1];
    return forms.other == null ? null : forms;
  }
  function pluralCat(x) {
    try { return new Intl.PluralRules(current() || "en").select(x); } catch (e) { return "other"; }
  }
  function pluralFallback(forms) {
    const cat = pluralCat(5);
    return forms[cat] != null ? forms[cat] : forms.other;
  }
  function pluralPick(forms, key, vars) {
    let name = null;
    if (vars) {
      if (vars.n != null) name = "n";
      else if (vars.count != null) name = "count";
      else { const m = /\{(\w+)\}/.exec(key); if (m) name = m[1]; }
    }
    // Only plain ASCII digits are a number here, exactly as in src/tui/locale.py: Number("") is 0.
    const raw = name == null ? "" : String(vars[name]).replace(PLURAL_STRIP, "");
    const x = /^[+-]?\d+(\.\d+)?$/.test(raw) ? Number(raw) : NaN;
    if (!isFinite(x)) return pluralFallback(forms);
    const cat = pluralCat(x);
    return forms[cat] != null ? forms[cat] : forms.other;
  }
  // Row 510: ENGLISH plural forms. English runs with an empty map (the English text is the key), so a value in
  // en.json such as "[one]{n} more volume ...[other]{n} more volumes ..." was never read and an English reader saw
  // the plural key beside a count of 1. en-plurals.json (generated from en.json by scripts/en_plurals.py, 2 KB) holds
  // the en.json values that open with a marker, and only tf() reads
  // them, and only while English is the language: t(), the DOM walker and every other path behave as before.
  let enPl = {};
  function setEnPlurals(d) {
    enPl = {};
    if (!d || typeof d !== "object") return;
    for (const k in d) if (k !== "_meta" && pluralForms(d[k])) enPl[k] = d[k];
  }
  function enPlural(s) { return (current() === "en" && enPl[s] != null) ? enPl[s] : null; }
  function pluralRev() {
    if (_plRevFor !== map) {
      _plRevFor = map; _plRev = {};
      for (const k in map) {
        const forms = pluralForms(map[k]);
        if (!forms) continue;
        const f = pluralFallback(forms);
        if (map[f] != null) continue;
        // Two keys whose no-number forms agree but whose other forms differ ("{n} article" and
        // "{n} article(s)" in Arabic) leave the text ambiguous: it is looked up to neither.
        if (_plRev[f] == null) _plRev[f] = k;
        else if (_plRev[f] !== "" && map[_plRev[f]] !== map[k]) _plRev[f] = "";
      }
    }
    return _plRev;
  }
  // <<< PLURAL FORMS
  function tf(s, vars) {
    if (s == null) return s;
    let key = s, out = map[s];
    if (out == null) out = enPlural(s);
    if (out == null) {
      const back = pluralRev()[s];
      if (back) { key = back; out = map[back]; } else out = s;
    }
    const forms = pluralForms(out);
    if (forms) out = pluralPick(forms, key, vars);
    if (vars) out = out.replace(/\{(\w+)\}/g, function (m, k) {
      return (vars[k] === undefined || vars[k] === null) ? m : String(vars[k]);
    });
    return out;
  }

  window.OOI18N = { setLang, apply, current, init, t, tf, ready, get meta() { return meta; } };
  if (document.readyState !== "loading") init();
  else document.addEventListener("DOMContentLoaded", init);
})();

// The language menu from the keyboard (row 1486, audit A8b-4), for the app and the task-manager page alike: opening it
// moves the focus to the language in use, the arrows, Home and End move along it, Enter or Space picks, Escape and Tab
// close it, and the focus goes back to the button. `open` is false when the menu is closed.
window.ooLangMenuKeys = function (menu, button, open) {
  if (button && button.setAttribute) button.setAttribute("aria-expanded", open ? "true" : "false");
  if (!open) {   // closed with the focus still inside it: the focus goes back to the button, never to nowhere
    if (button && button.focus && menu.contains(document.activeElement)) button.focus();
    return;
  }
  const items = Array.from(menu.children || []);
  const shut = () => { window.ooLangMenuKeys(menu, button, false); menu.hidden = true; };
  menu.onkeydown = (e) => {
    const at = items.indexOf(document.activeElement), n = items.length;
    const to = { ArrowDown: (at + 1) % n, ArrowUp: (at + n - 1) % n, Home: 0, End: n - 1 }[e.key];
    if (to !== undefined) items[to].focus();
    else if (e.key === "Enter" || e.key === " ") { 
      // An entry with its own key binding has been picked by it already: oo-on.js takes the person's own key, never a script's click.
      if (at >= 0 && !items[at].getAttribute("data-on-keydown")) { items[at].click(); shut(); }
    }
    else if (e.key === "Escape" || e.key === "Tab") shut();
    else return;
    if (e.key !== "Tab") e.preventDefault();
    e.stopPropagation();
  };
  const cur = items.find((d) => d.getAttribute("aria-current") === "true") || items[0];
  if (cur && cur.focus) cur.focus();
};
