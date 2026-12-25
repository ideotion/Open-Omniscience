/* The data-drive countdown (R86, 2026-09-29).
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 *
 * Loaded by BOTH the app and the unlock screen: a drive can be pulled while either is up.
 * It asks /api/system/data-volume once; only an install whose data folder sits on a drive
 * the first-launch step marked answers watched:true, and only then does it keep polling
 * (every 2 s, loopback, no database). The server owns the clock: the seconds shown are the
 * server's own count, so a slow tab never shows a deadline the server does not hold.
 * The same first answer carries whether the data folder is shared with other files (R711); if it is, a notice says what an
 * emergency wipe or a secure uninstall would and would not remove there.
 */
(function () {
  "use strict";
  var URL = "/api/system/data-volume";
  var box = null;
  var timer = null;

  function tr(s, vars) {
    var i = window.OOI18N;
    if (!i) return vars ? s.replace(/\{(\w+)\}/g, function (m, k) { return vars[k] == null ? m : String(vars[k]); }) : s;
    return vars ? i.tf(s, vars) : i.t(s);
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function ensureBox() {
    if (box) return box;
    // A modal <dialog>: the app's own dialogs (the welcome, the consent popup) sit in the
    // browser's top layer, where no z-index reaches, so a plain overlay drew BEHIND them
    // (seen in Chromium, 2026-09-29). Opened last, this one is on top of all of them.
    box = el("dialog", "dv-overlay");
    box.id = "data-volume-overlay";
    box.setAttribute("role", "alertdialog");
    box.setAttribute("aria-live", "assertive");
    box.style.cssText = "border:0;padding:0;background:transparent;max-width:calc(100vw - 32px)";
    // Esc must not dismiss it: the drive is still gone.
    box.addEventListener("cancel", function (ev) { ev.preventDefault(); });
    var card = el("div", "dv-card");
    card.style.cssText =
      "max-width:34rem;width:100%;background:var(--panel,#1b1f24);color:var(--fg,#e8e6e3);" +
      "border:1px solid var(--line,#444);border-radius:10px;padding:20px;line-height:1.5";
    var title = el("h2", "dv-title", "");
    // Focus lands on the title, never on «Close now»: an Enter meant for the page behind
    // must not close the app.
    title.tabIndex = -1;
    title.autofocus = true;
    card.appendChild(title);
    card.appendChild(el("p", "dv-count", ""));
    card.appendChild(el("p", "dv-body", ""));
    var cav = el("p", "card-caveat dv-caveat", "");
    cav.style.color = "var(--caveat,#eab44e)";
    card.appendChild(cav);
    card.appendChild(el("p", "dv-note", ""));
    var btn = el("button", "dv-close", "");
    btn.type = "button";
    btn.addEventListener("click", closeNow);
    card.appendChild(btn);
    box.appendChild(card);
    document.body.appendChild(box);
    try { box.showModal(); } catch (e) { box.setAttribute("open", ""); }
    return box;
  }

  function q(cls) { return box.querySelector("." + cls); }

  function render(s) {
    if (!s || s.phase === "ok" || !s.watched) {
      if (box) { box.remove(); box = null; }
      return;
    }
    ensureBox();
    // Something else closed it (a page-wide Esc handler did, in Chromium): the drive is
    // still gone, so it comes back.
    if (!box.open) { try { box.showModal(); } catch (e) { box.setAttribute("open", ""); } }
    var n = s.seconds_left == null ? "" : s.seconds_left;
    q("dv-title").textContent = tr("The drive holding your data was disconnected");
    q("dv-caveat").textContent = tr(
      "Anything written in the last moments before the drive was removed may be lost; the database itself stays consistent.");
    q("dv-note").textContent = tr("The disconnection was recorded for diagnostics.");
    var closeBtn = q("dv-close");
    closeBtn.textContent = tr("Close now");
    closeBtn.hidden = !(s.phase === "reconnect" || s.phase === "shutdown");
    if (s.phase === "reconnect") {
      q("dv-count").textContent = tr("Reconnect it within {n} s.", { n: n });
      q("dv-body").textContent = tr("Collection is paused until it is back.");
    } else if (s.phase === "shutdown") {
      q("dv-count").textContent = tr("The app will close in {n} s to protect your data.", { n: n });
      q("dv-body").textContent = tr("Reconnecting the drive now still restarts the app instead.");
    } else if (s.phase === "restarting") {
      q("dv-count").textContent = tr("The drive is back. The app is restarting to reopen your data.");
      q("dv-body").textContent = "";
      waitForRestart();
    } else {
      q("dv-count").textContent = tr("The app is closing. Reconnect the drive, then start the app again.");
      q("dv-body").textContent = "";
    }
  }

  function poll() {
    fetch(URL, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (!s || !s.watched) { stop(); return; }
        render(s);
      })
      .catch(function () { /* the server is restarting or has closed: keep the last message */ });
  }

  function stop() { if (timer) { clearInterval(timer); timer = null; } }

  function waitForRestart() {
    stop();
    var tries = 0;
    var t = setInterval(function () {
      tries += 1;
      fetch("/api/health", { cache: "no-store" })
        .then(function (r) { if (r.ok) { clearInterval(t); location.href = "/"; } })
        .catch(function () {});
      if (tries > 150) clearInterval(t);
    }, 2000);
  }

  function closeNow() {
    fetch(URL + "/close-now", { method: "POST" }).then(poll).catch(function () {});
  }

  // R711: the data folder is shared with other files (a home folder, a drive root, a folder that also holds the operator's own files). Said at
  // every start, on both pages, in a notice that stays until hidden for this page: an emergency wipe or a secure uninstall
  // there removes only the app's own files, which the operator must know before they ever need one. Not modal: the app works.
  // On the lock page it is part of the page, at the top of the card: that page is one column of controls (the terms, the passphrase),
  // and a box laid over the window would lie on one of them. In the app it stays at the bottom of the window.
  var SCOPE_TEXT = {
    home: "Your data folder is your home folder.",
    above_home: "Your data folder contains your home folder.",
    home_folder: "Your data folder is one of your own folders, such as Documents or Desktop.",
    drive_root: "Your data folder is the root of a drive.",
    mount_point: "Your data folder is the top of a mounted drive.",
    shared_folder: "Your data folder also holds files this app did not write.",
    linked_folder: "Your data folder is a link to a folder elsewhere.",
    unlistable: "The app cannot list your data folder."
  };

  function paintWhole(host, folders) {
    host.setAttribute("data-i18n-dyn", "");
    var parts = tr("Folders with the app’s own names ({folders}) are removed whole, even if you put files of your own in them.",
      { folders: "\u0001" }).split("\u0001");
    var names = document.createElement("bdi");
    names.setAttribute("translate", "no");
    names.setAttribute("dir", "ltr");
    names.appendChild(document.createTextNode(folders.join(", ")));
    host.replaceChildren(document.createTextNode(parts[0]), names, document.createTextNode(parts.slice(1).join("")));
  }

  function renderScope(sc) {
    if (!sc || !sc.broad || document.getElementById("data-scope-notice")) return;
    var n = el("div", "card-caveat data-scope-notice");
    n.id = "data-scope-notice";
    n.setAttribute("role", "status");
    var card = document.getElementById("main") ? null : document.querySelector("body > .card");
    n.style.cssText = card
      ? "margin:0 0 16px;padding:12px 14px;color:inherit;border:1px solid var(--caveat,currentColor);border-radius:8px;" +
        "line-height:1.45;text-align:start"
      : "position:fixed;left:16px;right:16px;bottom:16px;z-index:50;max-width:44rem;margin:0 auto;padding:12px 14px;" +
        "background:var(--panel,#1b1f24);color:var(--fg,#e8e6e3);border:1px solid var(--caveat,#eab44e);border-radius:8px;" +
        "line-height:1.45;box-shadow:0 4px 16px rgba(0,0,0,.3)";
    var head = el("p", "", tr(SCOPE_TEXT[sc.reason] || SCOPE_TEXT.shared_folder));
    head.style.cssText = "margin:0 0 4px;font-weight:600;color:var(--caveat," + (card ? "inherit" : "#eab44e") + ")";
    n.appendChild(head);
    var body = el("p", "", tr("An emergency wipe or a secure uninstall removes only this app’s own files there, and leaves the folder and everything else in it."));
    body.style.margin = "0 0 4px";
    n.appendChild(body);
    // R836 S1: the folders an erase removes whole, named by the server from the code's own list (data_scope.WHOLE_DIRS), never
    // typed here, so the sentence cannot drift from what the erase does; the names stay as the app writes them (translate="no").
    // Repainted on a language switch (data-i18n-dyn + the oo:langchange listener below).
    if (Array.isArray(sc.whole_folders) && sc.whole_folders.length) {
      var whole = el("p", "");
      whole.style.margin = "0 0 4px";
      whole.setAttribute("data-i18n-dyn", "");
      paintWhole(whole, sc.whole_folders);
      document.addEventListener("oo:langchange", function () { paintWhole(whole, sc.whole_folders); });
      n.appendChild(whole);
    }
    var adv = el("p", "", tr("To keep the app’s data apart, quit the app, move its files into a folder of their own and point OO_DATA_DIR at it."));
    adv.style.margin = "0 0 8px";
    n.appendChild(adv);
    var hide = el("button", "tiny secondary", tr("Hide"));
    hide.type = "button";
    hide.addEventListener("click", function () { n.remove(); });
    n.appendChild(hide);
    if (card) {
      n.querySelectorAll("p").forEach(function (p) { p.style.color = p.style.color || "inherit"; });
      card.insertBefore(n, card.firstChild);
      // A small window may already stand at the focused field, and a reload puts back where the page stood: the notice is shown first
      // (unlock.js, openAt).
      history.scrollRestoration = "manual";
      window.scrollTo(0, 0);
    } else document.body.appendChild(n);
  }

  // This install records another data folder than the one opened, because the default folder already held a library (src/launch_env.py).
  // Said on both pages at every start, in the page itself (never over a control): in the lock page's card, and above the app's content.
  // The two paths are answered only once the app is unlocked, so the lock page says it without them.
  var FOLDERS = "/api/system/data-folders";
  var COMMAND = /Win/.test(navigator.platform || "") ? ".venv\\Scripts\\open-omniscience panic --both" : ".venv/bin/open-omniscience panic --both";
  function renderOther(paths) {
    if (document.getElementById("data-other-notice")) return;
    var n = el("div", "card-caveat data-other-notice");
    n.id = "data-other-notice";
    n.setAttribute("role", "status");
    n.style.cssText = "max-width:44rem;margin:12px 0;padding:12px 14px;color:inherit;border:1px solid var(--caveat,currentColor);" +
      "border-radius:8px;line-height:1.45;text-align:start";
    var app = document.getElementById("main"), card = document.querySelector("body > .card");
    var lines = [["This app uses the library in the default folder, not the other data folder recorded for this install.", 1]];
    if (paths) lines.push(["Opened: {folder}", 0, paths.opened], ["Recorded, not opened: {folder}", 0, paths.recorded_not_opened]);
    else if (!app) lines.push(["Both folders are named here once the library is unlocked.", 0]);
    lines.push(["Nothing was moved, merged or deleted.", 0], ["An emergency wipe inside the app erases the folder in use, with everything of the app inside it, and no other folder. To erase both, open a terminal in the app’s folder and run {command}.", 0, COMMAND, "command"],
      ["To use the other folder, quit the app, set OO_DATA_DIR to it and start the app again. To keep this one and stop this message, remove the OO_DATA_DIR and OO_DATA_VOLUME_ID lines from oo.env in the app’s folder.", 0]);
    function paint() {
      n.replaceChildren();
      lines.forEach(function (l) {
        var p = el("p", "");
        p.setAttribute("data-i18n-dyn", "");
        p.style.cssText = l[1] ? "margin:0 0 4px;font-weight:600;color:var(--caveat,inherit)" : "margin:0 0 4px;overflow-wrap:anywhere;color:inherit";
        var parts = tr(l[0], { folder: "\u0001", command: "\u0001" }).split("\u0001");
        p.appendChild(document.createTextNode(parts[0]));
        if (parts.length > 1) {
          var name = document.createElement("bdi"), typed = l[3] ? document.createElement("code") : null;
          name.setAttribute("translate", "no");
          name.setAttribute("dir", "ltr");
          (typed || name).textContent = l[2];
          if (typed) { typed.style.whiteSpace = "nowrap"; name.appendChild(typed); }
          p.appendChild(name);
          p.appendChild(document.createTextNode(parts.slice(1).join("")));
        }
        n.appendChild(p);
      });
      var hide = el("button", "tiny secondary", tr("Hide"));
      hide.type = "button";
      hide.addEventListener("click", function () { n.remove(); });
      n.appendChild(hide);
    }
    paint();
    document.addEventListener("oo:langchange", paint);
    if (app) app.insertBefore(n, app.firstChild);
    else (card || document.body).appendChild(n);
  }

  function askOther() {
    fetch(FOLDERS, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (p) { renderOther(p && p.recorded_not_opened ? p : null); });
  }

  function start() {
    fetch(URL, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (s) renderScope(s.data_folder_scope);
        if (s && s.other_data_folder) askOther();
        if (!s || !s.watched) return;   // an install without a marked drive: nothing to watch
        render(s);
        timer = setInterval(poll, 2000);
      })
      .catch(function () {});
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
