/* Open Omniscience — the external-link confirm for the server-rendered readers.
 *
 * The article reader (/api/articles/{id}/view) and the law reader
 * (/api/law/documents/{id}/view) are standalone pages that do not load the SPA, and so
 * is a bulletin opened from the app. Any link that leaves the local copy is confirmed
 * first, honest about the exposure (invariant #7): every http(s) link to another host,
 * whatever its class, as the SPA's own guard does (row 1330: one link without the "ext"
 * class opened wikipedia.org unasked), and every a.ext. This was an inline <script> in each page; it moved here so
 * the CSP can drop script-src 'unsafe-inline' (Q1127 = a). The page names which
 * question it asks with <body data-ext-confirm="article|law">, and both consent
 * strings go through the i18n engine (x12), as they did inline. A bulletin is written in
 * its own language and must not be re-translated in place, so it loads no i18n engine and
 * carries the two sentences itself (data-ext-question, data-ext-note).
 */
(function () {
  "use strict";
  function leaves(a) {
    if (a.classList.contains("ext")) return true;
    if (!/^https?:/i.test(a.href)) return false;
    var host = "";
    try { host = new URL(a.href).hostname; } catch (_e) { return true; }   // unreadable: ask
    return !(host === "127.0.0.1" || host === "localhost" || host === location.hostname);
  }
  // Row 1037: a middle-click opens a link through "auxclick", never "click": it gets the same question (other buttons are left).
  function guard(e) {
    if (e.type === "auxclick" && e.button !== 1) return;
    var a = e.target.closest && e.target.closest("a[href]");
    if (!a || !leaves(a)) return;
    e.preventDefault();
    var t = (window.OOI18N && OOI18N.t) ? OOI18N.t : function (x) { return x; };
    var body = document.body;
    var law = body.getAttribute("data-ext-confirm") === "law";
    var ok = window.confirm(
      (body.getAttribute("data-ext-question") ||
       (law ? t("Open the official source on the public web?") : t("Open an EXTERNAL site on the public web?"))) +
      "\n\n" + a.href + "\n\n" +
      (body.getAttribute("data-ext-note") ||
       t("This leaves your local copy and makes a live request from your machine — the site may see your visit. Continue?")));
    if (ok) window.open(a.href, "_blank", "noopener");
  }
  document.addEventListener("click", guard);
  document.addEventListener("auxclick", guard);
})();
