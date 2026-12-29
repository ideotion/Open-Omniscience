/* Open Omniscience — the unlock / first-launch page's script, moved out of an inline <script> in unlock.html
   so the CSP can drop script-src 'unsafe-inline' (Q1127 = a, 0.5 row I). It loads at the
   same point in the page as the inline block did, so it runs in the same order. */
  (function () {
    if (window.OOI18N && OOI18N.init) { try { OOI18N.init(); } catch (e) {} }
    const $ = (id) => document.getElementById(id);
    const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
    // Where the page opens. With the shared-folder notice at the top of the card (data-volume.js) the page stays at the top, so the
    // notice is what a small window shows first; the control has the focus all the same, and typing brings it into view. Only the
    // first time: a later view (after a click further down) is scrolled to, as any focused control is.
    let _opened = false;
    const openAt = (el) => { el.focus({ preventScroll: !_opened && !!$("data-scope-notice") }); _opened = true; };

    async function post(path, body, extraHeaders) {
      const r = await fetch(path, { method: "POST",
        headers: Object.assign({ "Content-Type": "application/json" }, extraHeaders || {}), body: JSON.stringify(body) });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) { const e = new Error(data.detail || r.statusText); e.status = r.status; throw e; }
      return data;
    }

    // First launch leads with LANGUAGE selection, not the passphrase (maintainer
    // 2026-06-20). Picking a language persists it (localStorage oo.lang, shared with
    // the app) and translates this page, THEN the create-passphrase view is shown --
    // encryption-by-default is preserved, just reordered after the language choice.
    // Native name is the identifier (invariant #15); the flag is visual convention only.
    const LANGS = [
      ["en", "\u{1F1EC}\u{1F1E7}", "English"],   ["fr", "\u{1F1EB}\u{1F1F7}", "Français"],
      ["es", "\u{1F1EA}\u{1F1F8}", "Español"],   ["de", "\u{1F1E9}\u{1F1EA}", "Deutsch"],
      ["zh", "\u{1F1E8}\u{1F1F3}", "中文"],       ["hi", "\u{1F1EE}\u{1F1F3}", "हिन्दी"],
      ["ar", "\u{1F1F8}\u{1F1E6}", "العربية"],  ["bn", "\u{1F1E7}\u{1F1E9}", "বাংলা"],
      ["ru", "\u{1F1F7}\u{1F1FA}", "Русский"],  ["pt", "\u{1F1F5}\u{1F1F9}", "Português"],
      ["id", "\u{1F1EE}\u{1F1E9}", "Bahasa Indonesia"], ["ja", "\u{1F1EF}\u{1F1F5}", "日本語"],
    ];
    function showLanguageStep() {
      const list = $("lang-list");
      list.innerHTML = "";
      for (const [code, flag, name] of LANGS) {
        const b = document.createElement("button");
        b.type = "button"; b.className = "lang-btn"; b.setAttribute("lang", code);
        const f = document.createElement("span");
        f.className = "flag"; f.setAttribute("aria-hidden", "true"); f.textContent = flag;
        const nm = document.createElement("span"); nm.textContent = name;
        b.append(f, nm);
        b.addEventListener("click", () => pickLanguage(code));
        list.appendChild(b);
      }
      $("view-language").classList.remove("hidden");
      const first = list.querySelector("button"); if (first) openAt(first);
    }
    async function pickLanguage(code) {
      try { if (window.OOI18N && OOI18N.setLang) await OOI18N.setLang(code); } catch (e) {}
      $("view-language").classList.add("hidden");
      showLegalStep(code);   // accept the legal documents BEFORE the passphrase
    }

    // ---- First-launch legal step (chrome strings come from the endpoint) ---- //
    let _legalLang = "en", _legalVersion = "", _legalWord = "UNINSTALL", _legalDeclineToken = "", _legalRefused = "";
    // Row 1470: true while the page asks an installation that accepted an EARLIER version of the documents. It then says what
    // changed, offers "Not now", and never the first launch's decline: that one erases the library, and here there is one.
    let _legalUpdate = false;
    function escHtml(s) {
      return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
    }
    // Minimal, SAFE markdown -> HTML for OUR OWN trusted legal text: escape first,
    // then render headings / blockquotes / lists / bold / rules. Links become plain
    // text (no navigating away from this first-launch page).
    function renderLegalMarkdown(md) {
      const inline = (s) => escHtml(s)
        .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
        .replace(/`([^`]+)`/g, "$1")
        .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
      // Our legal docs are hand-wrapped at ~80 columns, so a **bold** span or a
      // list item routinely continues onto the NEXT physical source line with no
      // blank line between (markdown's normal soft-wrap). Inline formatting must
      // run on the whole JOINED logical block, never per raw physical line -- else
      // a bold span split across the wrap mismatches with a UNRELATED "**" later
      // in the text, rendering literal asterisks and wrongly-bolded text.
      let html = "", inList = false, inQuote = false;
      let quoteBuf = [], listBuf = [], paraBuf = [];
      const flushQuote = () => { if (quoteBuf.length) { html += "<div>" + inline(quoteBuf.join(" ")) + "</div>"; quoteBuf = []; } };
      const flushItem = () => { if (listBuf.length) { html += "<li>" + inline(listBuf.join(" ")) + "</li>"; listBuf = []; } };
      const flushPara = () => { if (paraBuf.length) { html += "<p>" + inline(paraBuf.join(" ")) + "</p>"; paraBuf = []; } };
      const closeList = () => { flushItem(); if (inList) { html += "</ul>"; inList = false; } };
      const closeQuote = () => { flushQuote(); if (inQuote) { html += "</blockquote>"; inQuote = false; } };
      for (const raw of md.split(/\r?\n/)) {
        const line = raw.replace(/\s+$/, "");
        if (/^#{1,6}\s/.test(line)) {
          flushPara(); closeList(); closeQuote();
          const tag = line.match(/^#+/)[0].length <= 2 ? "h2" : "h3";
          html += "<" + tag + ">" + inline(line.replace(/^#+\s*/, "")) + "</" + tag + ">";
        } else if (/^>\s?/.test(line)) {
          flushPara(); closeList();
          if (!inQuote) { html += "<blockquote>"; inQuote = true; }
          const content = line.replace(/^>\s?/, "");
          if (content.trim() === "") flushQuote(); // a paragraph break WITHIN the quote
          else quoteBuf.push(content);
        } else if (/^[-*]\s/.test(line)) {
          flushPara(); closeQuote(); flushItem();
          if (!inList) { html += "<ul>"; inList = true; }
          listBuf.push(line.replace(/^[-*]\s/, ""));
        } else if (/^(---+|\*\*\*+)$/.test(line)) {
          flushPara(); closeList(); closeQuote(); html += "<hr>";
        } else if (line.trim() === "") {
          flushPara(); closeList(); closeQuote();
        } else if (inList && listBuf.length) {
          listBuf.push(line.trim()); // lazy continuation of the current list item
        } else if (inQuote && quoteBuf.length) {
          quoteBuf.push(line.trim()); // lazy continuation of the current quoted paragraph
        } else {
          closeQuote(); closeList(); paraBuf.push(line.trim());
        }
      }
      flushPara(); closeList(); closeQuote();
      return html;
    }
    async function legalUpdatePending() {
      try { return !!(await (await fetch("/api/legal/consent")).json()).update; } catch (e) { return false; }
    }
    function legalUpdateDone() {
      const card = document.querySelector(".card"); if (card) card.classList.remove("wide");
      $("view-legal").classList.add("hidden");
      _legalUpdate = false;
      boot(true);
    }
    async function showLegalStep(code, update) {
      _legalLang = code;
      _legalUpdate = !!update;
      try {
        const data = await (await fetch("/api/legal/documents?lang=" + encodeURIComponent(code))).json();
        _legalVersion = data.version || "";
        _legalWord = data.confirm_word || "UNINSTALL";
        _legalDeclineToken = data.action_token || "";  // row 1034: the decline is refused without it
        const ui = data.ui || {};
        _legalRefused = ui.decline_refused || "";
        $("lg-heading").textContent = ui.heading || "Legal documents";
        $("lg-intro").textContent = ui.intro || "";
        if (_legalUpdate) {
          $("lg-heading").textContent = ui.update_heading || "The legal documents have changed";
          $("lg-intro").textContent = "";
          $("lg-update-what").textContent = ui.update_what || "";
          $("lg-update-same").textContent = ui.update_same || "";
          $("lg-update").classList.remove("hidden");
        }
        if (ui.update_later_btn) $("lg-later").textContent = ui.update_later_btn;  // else the page's own words stay
        $("lg-draft").textContent = ui.draft_note || "";
        const trans = $("lg-trans");
        if (data.is_translation) { trans.textContent = ui.translation_note || ""; trans.classList.remove("hidden"); }
        else trans.classList.add("hidden");
        $("lg-accept-label").textContent = ui.accept_label || "I have read and accept these documents.";
        $("lg-accept").textContent = ui.accept_btn || "Accept and continue";
        $("lg-decline").textContent = ui.decline_btn || "Decline";
        $("lg-download").textContent = ui.download_btn || "Download the documents";
        $("lg-decline-warn").textContent = ui.decline_warn || "";
        $("lg-decline-type").textContent = ui.decline_type || "To confirm, type UNINSTALL:";
        $("lg-decline-confirm").textContent = ui.decline_confirm_btn || "Uninstall and erase the app's data";
        $("lg-decline-cancel").textContent = ui.decline_cancel_btn || "Cancel";
        const docs = (data.documents || []).map((d, i) =>
          (i ? '<div class="doc-sep"></div>' : "") + renderLegalMarkdown(d.markdown || "")).join("");
        $("lg-docs").innerHTML = docs || ("<p>" + escHtml(ui.error || "Could not load the legal documents.") + "</p>");
      } catch (e) {
        $("lg-msg").textContent = (e && e.message) || "Could not load the legal documents.";
      }
      const card = document.querySelector(".card"); if (card) card.classList.add("wide");
      $("lg-later").classList.toggle("hidden", !_legalUpdate);
      $("lg-decline").classList.toggle("hidden", _legalUpdate);
      $("view-legal").classList.remove("hidden");
      openAt(_legalUpdate ? $("lg-update") : $("lg-docs"));  // a screen reader starts at what changed, not past it
    }
    function legalToPassphrase() {
      const card = document.querySelector(".card"); if (card) card.classList.remove("wide");
      $("view-legal").classList.add("hidden");
      $("view-create").classList.remove("hidden");
      const pw1 = $("pw1"); if (pw1) pw1.focus();
    }
    // The data-location step sits BETWEEN the two. It is skipped -- silently and
    // deliberately -- whenever the backend says the choice is not offerable: an
    // operator who already set OO_DATA_DIR themselves, or any state but `fresh`.
    // Showing a control that cannot be honoured would be worse than not showing one.
    // The search-history choice sits right after the legal step (Q614's note), before
    // the data location and the passphrase. It writes nothing but a browser key: the app
    // applies it on its first load, when there is a corpus to hold the setting.
    function legalToHistory() {
      const card = document.querySelector(".card"); if (card) card.classList.remove("wide");
      $("view-legal").classList.add("hidden");
      $("view-history").classList.remove("hidden");
      const c = $("hs-continue"); if (c) c.focus();
    }
    function historyToDataLocation() {
      try { localStorage.setItem("oo.search.history.firstrun", $("hs-on").checked ? "on" : "off"); }
      catch (e) { /* a private window: the default (off) simply stands */ }
      $("view-history").classList.add("hidden");
      legalToDataLocation();
    }
    async function legalToDataLocation() {
      const card = document.querySelector(".card"); if (card) card.classList.remove("wide");
      $("view-legal").classList.add("hidden");
      let info = null;
      try { info = await (await fetch("/api/system/data-location")).json(); } catch (e) { info = null; }
      if (!info || !info.offerable) { legalToPassphrase(); return; }
      $("dl-default-path").textContent = info.data_dir || "";
      $("view-datadir").classList.remove("hidden");
      const c = $("dl-continue"); if (c) c.focus();
    }
    function dlToPassphrase() {
      $("view-datadir").classList.add("hidden");
      $("view-create").classList.remove("hidden");
      const pw1 = $("pw1"); if (pw1) pw1.focus();
    }
    // A chosen folder only takes effect at the NEXT start, so this process must not go
    // on to create a corpus: it would land in the OLD folder while the recorded choice
    // pointed elsewhere -- the orphaning the whole step exists to prevent. So the flow
    // ENDS here, saying what happened and what to do, with a button that stops the app.
    function dlRestartRequired(path) {
      const card = document.querySelector(".card");
      card.classList.remove("wide");
      card.innerHTML = "";
      const h = document.createElement("h1");
      h.textContent = t("Your corpus folder is set");
      const p1 = document.createElement("p");
      p1.textContent = t("Open Omniscience will use this folder the next time it starts:");
      // The path in an inline .path span (U-4): LTR inside the paragraph, while the
      // paragraph keeps the card's own alignment.
      const p2 = document.createElement("p");
      const p2path = document.createElement("span");
      p2path.className = "path"; p2path.textContent = path || "";
      p2.appendChild(p2path);
      const p3 = document.createElement("p");
      p3.textContent = t("Nothing has been created yet. Stop the app and start it again to continue setting it up.");
      const b = document.createElement("button");
      b.id = "dl-stop"; b.textContent = t("Stop the app now");
      card.appendChild(h); card.appendChild(p1); card.appendChild(p2);
      card.appendChild(p3); card.appendChild(b);
    }
    // The probe answers "could the corpus live here", and its warnings are DATA
    // (machine-readable codes + numbers) rendered here as sentences. A warning never
    // blocks: this project does not hard-block on a judgement that belongs to the
    // operator -- it says what it measured and lets them decide.
    function dlWarningText(w) {
      if (!w || !w.code) return "";
      if (w.code === "already_has_a_corpus")
        return t("This folder already holds an Open Omniscience corpus. Continuing will open it rather than create a new one.");
      if (w.code === "parent_is_already_a_corpus")
        return t("That folder looks like an existing Open Omniscience data folder. Continuing creates a new, empty corpus inside it and leaves the existing one alone.");
      if (w.code === "volatile_filesystem")
        return t("This folder is on a RAM-backed filesystem. Anything written here is lost when the machine restarts.");
      if (w.code === "low_free_space")
        return t("Little free space on this drive:") + " " + (w.free_human || "");
      return w.text || "";
    }
    function dlRefusalText(out) {
      const c = out && out.reason_code;
      if (c === "not_absolute") return t("Enter the full path to the folder, starting from the top of the filesystem.");
      if (c === "empty") return t("Enter a folder.");
      if (c === "not_writable") return t("This app cannot write in that folder.");
      if (c === "cannot_create") return t("That folder could not be created.");
      return (out && out.reason) || t("That folder cannot be used.");
    }
    async function dlProbe() {
      return await post("/api/system/data-location/check", { path: $("dl-path").value });
    }
    async function dlCheck() {
      const box = $("dl-report"), txt = $("dl-report-text");
      $("dl-msg").textContent = "";
      try {
        const out = await dlProbe();
        // Built as nodes rather than one string, so the path rides in its own LTR .path
        // span (U-4) instead of being reordered inside the Arabic sentence around it.
        txt.textContent = "";
        if (out.usable) {
          txt.appendChild(document.createTextNode(t("This folder can be used. Your corpus will live in:") + " "));
          const sp = document.createElement("span");
          sp.className = "path"; sp.textContent = out.path || "";
          txt.appendChild(sp);
        } else {
          txt.appendChild(document.createTextNode(dlRefusalText(out)));
        }
        (out.warnings || []).forEach((w) => {
          const s2 = dlWarningText(w);
          if (s2) txt.appendChild(document.createTextNode(" " + s2));
        });
        box.classList.remove("hidden");
        box.classList.toggle("danger", !out.usable);
      } catch (e) {
        txt.textContent = (e && e.message) || t("That folder cannot be used.");
        box.classList.remove("hidden"); box.classList.add("danger");
      }
    }
    async function dlContinue(btn) {
      $("dl-msg").textContent = "";
      if (!$("dl-custom").checked) { dlToPassphrase(); return; }
      btn.disabled = true;
      try {
        const out = await post("/api/system/data-location", { path: $("dl-path").value });
        dlRestartRequired(out && out.path);
      } catch (e) {
        $("dl-msg").textContent = (e && e.message) || t("That folder cannot be used.");
        btn.disabled = false;
      }
    }

    function showUninstalling(msg) {
      const card = document.querySelector(".card");
      card.classList.remove("wide");
      card.innerHTML = "<h1>Open Omniscience</h1>";
      const p = document.createElement("p");
      p.style.textAlign = "center"; p.textContent = msg;
      card.appendChild(p);
    }

    // ---- Row 1034 (R1032): wipe without unlocking ---------------------------------------------------------- //
    // A locked app can still be wiped without its passphrase. The panic wipe and the uninstall are offered here with the SAME
    // confirmations the app asks inside (the same keyed sentences, the same typed WIPE / UNINSTALL), and the server accepts
    // them only from this page: the browser sends its Origin, and the per-start token is read afresh (never stored, never in
    // a URL). The result says what the erase reported and never more: no "crypto-erased" pill, which the full panel gives
    // only from evidence this screen does not draw.
    const tfl = (s, vars) => ((window.OOI18N && OOI18N.tf) ? OOI18N.tf(s, vars)
      : t(s).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
    // The same entries the app's own wipe removes from the browser (app-backup.js _wipePageStorage; a test keeps the two equal).
    const _PAGE_KEYS = ["oo.climate.place", "oo.an.tabs.v1", "oo.search.history.firstrun", "oo.export.lastDir",
      "oo.feed.mark.shuffled", "oo.feed.mark.recent"];
    function _lockWipePageStorage() {
      const keys = _PAGE_KEYS.slice();
      try {
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const k = localStorage.key(i);
          if (k && k.startsWith("oo.an.prov.")) keys.push(k);
        }
      } catch (_e) { /* storage may be unavailable */ }
      for (const k of keys) { try { localStorage.removeItem(k); } catch (_e) { /* idem */ } }
      try { if (typeof sessionStorage !== "undefined") sessionStorage.removeItem("oo.ui.simple.state"); } catch (_e) { /* idem */ }
    }
    async function _actionHeaders() {
      const r = await (await fetch("/api/legal/action-token")).json();
      return { [(r && r.header) || "X-OO-Action-Token"]: (r && r.token) || "" };
    }
    function _lockWipeFailed(key, e) {
      $("lw-msg").textContent = e && e.status === 403
        ? t("This action is accepted only from the app's own page; reload the page and try again.")
        : tfl(key, { error: e && e.message ? t(e.message) : "" });
    }
    // Row 1499: locked, the app has not opened the library, so it cannot confirm one kept elsewhere; said before the question (and in unlock.html, at Decline)
    const _LIBRARY_ELSEWHERE = "If your library file is kept outside the data folder (by a DATABASE_URL set by hand, or a link), it is NOT erased here. To erase it too, unlock the app and use its own uninstall, which has a box for it.";
    const _BROWSER_LINE = "Your browser's own history and cache are outside the app's reach: its history keeps the addresses of the pages you opened here, searches included, and versions up to 0.6.0 also let its cache keep the articles you read. Clear them in your browser (Clear browsing data: browsing history and cached files).";
    // The SAME predicate as the app's own result panel (app-backup.js panicWipe, `clean`): every field it reads is read here
    // (tests/test_wipe_while_locked_row1034.py keeps the two lists equal), so this screen never calls a result clean that the
    // app would not. Only a clean result may say "crypto-erased", that the key data was overwritten, or that the app starts anew.
    function _eraseClean(r) {
      const n = (v) => Number(v) || 0;
      const sum = (o) => (o && typeof o === "object") ? Object.values(o).reduce((a, v) => a + (Number(v) || 0), 0) : 0;
      const lf = (r.linked_files && typeof r.linked_files === "object") ? r.linked_files : {};
      const shaped = (r.shaped_left && typeof r.shaped_left === "object") ? r.shaped_left : {};
      const seg = (r.corpus_segments && typeof r.corpus_segments === "object") ? r.corpus_segments : {};
      const back = r.folder_back === true;
      const keptForeign = r.folder_kept_foreign === true;
      const notRemoved = !back && r.scope === "data-folder" && r.removed === false && r.drive_absent !== true && r.drive_lost !== true
        && (!keptForeign || (r.not_removed || []).length > 0);
      const segShort = Math.max(n(seg.partially_overwritten) + n(seg.not_overwritten) + n(seg.left),
        (seg.corpus === "not_overwritten" || seg.corpus === "partially_overwritten") ? 1 : 0);
      const shapedN = Object.keys(shaped).filter((f) => n(shaped[f]) > 0).reduce((a, f) => a + n(shaped[f]), 0);
      return (r.other_holder || "unknown") === "none" && n(r.unlisted_folders) === 0 && !(Array.isArray(r.mounts_left) && r.mounts_left.length) && !(Array.isArray(r.migration_copy_left) && r.migration_copy_left.length) && n(r.partially_overwritten) === 0
        && n(r.not_overwritten) === 0 && !back && !notRemoved && r.keys_link !== true
        && !((r.not_removed || []).length > 0 || n(r.keys_left) > 0) && !shapedN
        && !(Array.isArray(r.hf_token_left) && r.hf_token_left.length) && !n(lf.left) && !n(lf.refused) && !n(lf.keys)
        && r.drive_absent !== true && r.drive_lost !== true && r.encrypted_corpus === true
        && r.corpus_encryption !== "encrypted_key_left" && r.at_rest_record !== "left"
        && !(sum(r.copies_partially_overwritten) + sum(r.copies_not_overwritten)) && !segShort
        && !(Array.isArray(r.separate_stores) && r.separate_stores.length)  // row 1610: a database that was not encrypted
        && !(r.audit_logs && Array.isArray(r.audit_logs.left) && r.audit_logs.left.length)  // row 1238: a log file still there
        && !(r.audit_logs && Array.isArray(r.audit_logs.removed_not_overwritten) && r.audit_logs.removed_not_overwritten.length);
    }
    function _lockPanicLines(r) {
      const clean = _eraseClean(r);
      const driveAbsent = r.drive_absent === true;
      const lines = [t(driveAbsent ? "erase failed" : clean ? "crypto-erased" : "erase may be incomplete")];
      if (r.offline === true && !clean) lines.push(t("Offline — every new network request is refused. One in-flight request may finish."));
      if (driveAbsent) {
        lines.push(t(r.drive_unidentified === true
          ? "The data drive could not be identified. Nothing on it was checked or erased. The data on that drive still exists."
          : "The data drive was not present. Nothing on it was checked or erased. The data on that drive still exists."));
      }
      lines.push(tfl(driveAbsent ? "Files erased outside the data drive: {done} of {total}." : "{done} of {total} files erased.",
        { done: String(r.files_wiped || 0), total: String(r.files_seen || 0) }));
      // Row 1238 (R1112): the app's log folder, what was removed and by name what is still there (never said to be gone).
      const audit = r.audit_logs && typeof r.audit_logs === "object" ? r.audit_logs : null;
      if (audit) {
        const ltr = (x) => "\u2066" + x + "\u2069";  // names and the folder kept left-to-right inside a right-to-left sentence
        // at most 20 names per list, then how many more (as the command line says them)
        const names = (xs) => ltr(xs.slice(0, 20).join(", ")) + (xs.length > 20 ? " " + tfl("+ {n} more (not shown)", { n: String(xs.length - 20) }) : "");
        // "." is the folder not erased, said in its own line; what else the report names (such as the install folder's earlier
        // audit/, by full path) is said whether or not the folder itself was erased
        const left = Array.isArray(audit.left) ? audit.left.map(String).filter((x) => x !== ".") : [];
        const unwritten = Array.isArray(audit.removed_not_overwritten) ? audit.removed_not_overwritten.map(String) : [];
        const kept = Array.isArray(audit.kept) ? audit.kept.map(String) : [];  // not the app's: named, never erased or counted against
        const head = audit.not_erased
          ? tfl("The app’s log folder ({folder}) was not erased: remove the log files in it by hand.", { folder: ltr(String(audit.path || audit.folder || "audit")) })
          : (Number(audit.seen) || left.length || unwritten.length || kept.length)
            ? tfl("The app’s log folder ({folder}): {done} of {total} files overwritten and removed.",
              { folder: ltr(String(audit.path || audit.folder || "audit")), done: String(Number(audit.overwritten) || 0), total: String(Number(audit.seen) || 0) })
            : "";
        if (head) lines.push(head
          + (unwritten.length ? " " + t("Removed but not overwritten in full (a link, a file that also had another name, or a write that failed), so their content may still be on the disk:") + " " + names(unwritten) : "")
          + (left.length ? " " + t("These are still in it, so the erase of the logs is not complete: remove them by hand.") + " " + names(left) : "")
          + (kept.length ? " " + t("Not the app’s, left untouched:") + " " + names(kept) : ""));
      }
      // Row 1326: what is mounted inside the data folder from another place, left alone and named (at most 20, then how many more)
      const mountsLeft = Array.isArray(r.mounts_left) ? r.mounts_left.map(String) : [];
      if (mountsLeft.length) lines.push(t("These are mounted inside the data folder from another place, so the erase did not remove them. It erased in them only files it knows by the app’s own names: check them by hand.") + " \u2066" + mountsLeft.slice(0, 20).join(", ") + "\u2069"
        + (mountsLeft.length > 20 ? " " + tfl("+ {n} more (not shown)", { n: String(mountsLeft.length - 20) }) : ""));
      // Row 1623: the whole copy of the library that migrate-countries made, still there: named with its folder
      const migrationLeft = Array.isArray(r.migration_copy_left) ? r.migration_copy_left.map(String) : [];
      if (migrationLeft.length) lines.push(t("The command migrate-countries made a whole copy of your library, and this erase did not remove it. Delete it yourself. It is in:") + " \u2066" + migrationLeft.join(", ") + "\u2069");
      if (r.drive_lost === true) lines.push(t("The data drive disconnected during the erase: it was only partially erased, and what was left on it could not be checked."));
      const enc = {
        encrypted: "The main database was encrypted, and its key data was overwritten.",
        encrypted_key_left: "The main database was encrypted, but its first page could not be overwritten, so its key may still be on the disk.",
        not_encrypted: "The main database was not encrypted.",
        unknown: "Whether the main database was encrypted could not be determined.",
      }[r.corpus_encryption];
      if (enc) lines.push(t(enc));
      const ps = r.plaintext_store && typeof r.plaintext_store === "object" ? r.plaintext_store : null;
      const psState = ps ? (ps.form === "unknown" ? {
        overwritten: "The main database was overwritten in full.",
        partially_overwritten: "The main database was only partially overwritten.",
        not_overwritten: "The main database was not overwritten.",
        first_page: "The main database had its first page overwritten.",
      } : {
        overwritten: "The unencrypted main database was overwritten in full.",
        partially_overwritten: "The unencrypted main database was only partially overwritten.",
        not_overwritten: "The unencrypted main database was not overwritten.",
        first_page: "The unencrypted main database had its first page overwritten.",
      })[ps.state] : null;
      const storeReason = {
        absent: "It was no longer there.",
        unidentified: "It could not be identified, so nothing there was touched.",
        changed: "Another file was at its place, so nothing there was touched.",
        drive: "The data drive changed or went away during the erase, so it was not rewritten.",
        reserve: "The overwrite stopped to leave free space on a nearly full disk.",
        write_failed: "A write to it failed.",
        stopped: "The overwrite was stopped before it finished.",
        pool: "The app's own connection to it could not be confirmed closed.",
      };
      if (psState) {
        const psReason = storeReason[ps.reason];
        lines.push([t(psState)].concat(ps.state === "first_page" ? [t("The rest was not overwritten.")] : [])
          .concat(psReason ? [t(psReason)] : [])
          .concat(ps.touched === true ? [t(ps.deleted === true ? "It was deleted." : "It could not be deleted: remove it by hand.")] : [])
          .join(" "));
      }
      if (r.encrypted_corpus !== true && (r.encrypted_corpus === false || Number(r.files_seen) > 0 || ps)) {
        lines.push(t(r.encrypted_corpus === false
          ? "The main database was not encrypted, so no key was destroyed: old pages of it may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."
          : "The main database could not be confirmed as encrypted, so this erase cannot promise it is unreadable: old pages of it may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."));
      }
      // Row 1610: each database kept apart from the library (the custody log, a lane) that was not encrypted, or not shown to be: one line per store.
      const separate = Array.isArray(r.separate_stores) ? r.separate_stores.filter((s) => s && typeof s === "object") : [];
      for (const s of separate) {
        const state = {
          overwritten: "It was overwritten in full.",
          partially_overwritten: "It was only partially overwritten.",
          first_page: "Its first page was overwritten.",
        }[s.state] || "It was not overwritten.";
        lines.push([tfl(s.form === "plain" ? "{store}: this database was not encrypted." : "{store}: this database could not be confirmed as encrypted.",
          { store: "\u2066" + String(s.store) + "\u2069" }), t(state)]
          .concat(s.state === "first_page" ? [t("The rest was not overwritten.")] : [])
          .concat(storeReason[s.reason] ? [t(storeReason[s.reason])] : [])
          .concat(s.touched === true ? [t(s.deleted === true ? "It was deleted." : "It could not be deleted: remove it by hand.")] : [])
          .join(" "));
      }
      if (separate.length) lines.push(t("Old pages of these databases may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."));
      if (clean) lines.push(t("The key data of the encrypted library was overwritten: without the passphrase, the library cannot be read."));
      if (r.limit) lines.push(t(String(r.limit)));
      const holder = r.other_holder || "unknown";
      if (holder === "held") lines.push(t("Another program had the database open during the erase, so the erase may be incomplete: that program may have written the database’s key material back to the disk. Close that program or restart the computer."));
      else if (holder !== "none") lines.push(t("The erase could not check whether another program had the database open. If one did, the erase may be incomplete: close such a program or restart the computer."));
      if (r.removed === true && r.folder_kept_foreign !== true) lines.push(t("The data folder was removed."));
      if (!clean) lines.push(t("Not everything could be confirmed erased: some data or key material may remain on this computer."));
      if (clean && r.removed === true) lines.push(t("The wipe ran. Open the app again: it starts as a new install."));
      return lines;
    }
    // Row 1627 (R1242): the free-space overwrite, offered here as in the app's own panel, with the same words. Never for a drive that is
    // not there or went away: it would write to whatever disk is at its place.
    function _lockOffer(box, r) {
      if (r.drive_absent === true || r.drive_lost === true) return;
      const line = (key) => { const p = document.createElement("p"); p.textContent = t(key); box.appendChild(p); return p; };
      const notRun = line("The free disk space has not been overwritten.");
      line(r.encrypted_corpus === true
        ? "Someone who has this disk and your passphrase may still be able to read the erased library from freed disk space. The step against this is to overwrite the free disk space now. Three passes are recommended: in tests, one pass was not enough."
        : r.encrypted_corpus === false ? "Your store was not encrypted, so a full disk-overwrite is recommended before you stop."
          : "Your store could not be confirmed as encrypted, so a full disk-overwrite is recommended before you stop.");
      if (r.encrypted_corpus === true) line("Plaintext left on the disk from before the corpus was encrypted in place is not covered by this: overwriting free space may reach it, but not reliably on SSDs or copy-on-write file systems, and only full-disk encryption that was on when it was written protects it.");
      const row = document.createElement("div");
      for (const [passes, label] of [[1, "Single pass"], [3, "Triple pass (recommended)"], [8, "Octuple pass"]]) {
        const b = document.createElement("button");
        b.type = "button"; b.className = "danger"; b.textContent = t(label);
        b.addEventListener("click", (ev) => { if (ev.isTrusted === true) _lockScrub(box, row, notRun, passes); });
        row.appendChild(b);
      }
      box.appendChild(row);
      line("This may take several hours on a large disk. Restart the app when you are done.");
    }
    // Row 1627: an overwrite can take hours, longer than a browser waits for an answer (Firefox: five minutes). When the answer is cut off, the
    // page asks how it ended until it did. A refusal by the server is an answer, never a cut-off one.
    async function ooOverwriteAnswer(ask, passes) {
      const before = (await ask({ confirm: true, result: true })).run;
      try { return await ask({ confirm: true, passes }); } catch (e) {
        if (e && e.status) throw e;
        for (let lost = 0; ;) {
          let s = null;
          try { s = await ask({ confirm: true, result: true }); lost = 0; } catch (again) {
            if ((again && again.status) || (lost += 1) > 12) throw e;  // a minute without any answer: the app is gone
          }
          if (s && s.run === before) throw e;  // the request never reached the server: the answer there is an earlier overwrite's
          if (s && s.result) return s.result;
          if (s && !s.running) throw e;
          await new Promise((done) => setTimeout(done, 5000));
        }
      }
    }
    async function _lockScrub(box, row, notRun, passes) {
      if (!confirm(t("Overwrite all free disk space on this machine? This cannot be undone and can take several hours on a large disk."))) return;
      const buttons = Array.from(row.querySelectorAll("button"));
      const out = document.createElement("p");
      buttons.forEach((b) => { b.disabled = true; });
      out.textContent = t("Running full overwrite… this can take a while.");
      box.appendChild(out);
      try {
        const headers = await _actionHeaders();
        const r = await ooOverwriteAnswer((body) => post("/api/safety/secure-erase", body, headers), passes);
        if (r.scrub_not_done) {
          out.textContent = t({
            other_drive: "Free disk space was not overwritten: the folder above the erased data folder is on another drive, so writing there would not reach the erased data.",
            drive_unread: "Free disk space was not overwritten: the app could not tell which drive held the erased data folder.",
            nothing_written: "Free disk space was not overwritten: nothing could be written on the drive that held the data, which may already be full.",
          }[r.scrub_not_done] || "Free disk space was not overwritten: no folder on the drive that held the data could be used for it.");
        } else {
          notRun.remove();
          out.textContent = [t("Full overwrite complete. Restart the app."), t(String(r.limit || ""))]
            .concat(passes > Number(r.passes) ? [tfl("Passes that wrote something: {done} of {asked}.", { done: String(r.passes), asked: String(passes) })] : [])
            .concat(r.library_elsewhere === true ? [t("The library file was on another drive, which this overwrite did not reach.")] : [])
            .concat(Number(r.files_still_open) > 0 ? [t("The app still had some erased files open, so their disk space was not overwritten. Run the overwrite again in a minute.")] : [])
            .concat(r.scrub_folder_left ? [tfl("The overwrite could not remove all its temporary files from {path}: remove that folder by hand.", { path: "\u2068" + r.scrub_folder_left + "\u2069" })] : [])
            .join(" ");
        }
      } catch (e) { out.textContent = tfl("Full overwrite failed: {error}", { error: (e && e.message) || "" }); }
      buttons.forEach((b) => { b.disabled = false; });
    }
    async function lockPanic(btn) {
      // Row 610: the at-rest state cannot be read while locked, so the first-page line is said (said when in doubt).
      if (!confirm(t("PANIC WIPE: irreversibly delete the corpus, the keys and the app’s logs on this machine, and the searches this page kept in the browser?") + "\n\n" +
                   t(_BROWSER_LINE) + "\n\n" +
                   t("On this system, the erase overwrites only the first page of an unencrypted main database; the rest of that file is deleted but not overwritten, so it may be recoverable from the disk.") + "\n\n" +
                   t("This cannot be undone. Type-confirm follows."))) return;
      if (prompt(t("To confirm, type WIPE in capitals:")) !== "WIPE") { $("lw-msg").textContent = t("Panic wipe cancelled."); return; }
      btn.disabled = true; $("lw-msg").textContent = "";
      _lockWipePageStorage();
      // Row 1610: the answer comes only once every unencrypted database is overwritten in full, so the page says that it is running.
      const box = $("lw-result");
      box.textContent = t("The erase is running. It can take several minutes when a database is not encrypted. Closing this page does not stop it; quitting the app does.");
      try {
        const r = await post("/api/safety/panic", { confirm: true }, await _actionHeaders());
        _lockWipePageStorage();
        const lines = _lockPanicLines(r);
        box.textContent = "";
        for (const l of lines) { const p = document.createElement("p"); p.textContent = l; box.appendChild(p); }
        _lockOffer(box, r);
      } catch (e) {
        box.textContent = "";
        _lockWipeFailed("Panic wipe failed: {error}", e); btn.disabled = false;
        // Row 1337: 500 is an erase that failed after it was accepted, and the app went offline before it began; a refusal (4xx) changed nothing.
        if (e && e.status === 500) $("lw-msg").textContent += " " + t("Offline — every new network request is refused. One in-flight request may finish.");
      }
    }
    // Row 1751 (R1271): what no backup holds, the same list as app-backup.js _NOT_IN_BACKUP, said before the wipe can be confirmed
    const _NOT_IN_BACKUP = [
      ["Bulletin editions", "bulletin/editions"],
      ["Import reports", "import_reports"],
      ["Keyword rings loaded or changed on this computer", "rings/keyword_rings_local.yml"],
      ["Excluded keywords", "keyword_filter.json"],
      ["Newsletter draft", "briefing_draft.json"],
      ["Dismissed cards and the reasons given", "briefing_dismissed.json, briefing_dismiss_reasons.json"],
      ["Local anchor book of the custody log", "anchors.db"],
      ["Custody entries still waiting to be written to the log", "custody_pending.jsonl, custody_pending.unreadable"],
    ];
    const _WIPE_NOT_IN_BACKUP = "A backup does not hold these eight things, and this wipe erases them. To keep them, close the app first and copy them from the data folder. Apart from the anchor book of an encrypted library, the copies are not encrypted:";
    async function lockUninstall(btn) {
      const mode = ($("lw-mode") || {}).value || "minimal";
      const removeFolder = mode === "full" || mode === "secure";
      const wipeData = mode === "secure";
      if (wipeData) {
        const backFirst = confirm(t("This mode WIPES your data and keys — IRREVERSIBLE.") + "\n\n" +
          t(_WIPE_NOT_IN_BACKUP) + "\n" + _NOT_IN_BACKUP.map(([what, file]) => `- ${t(what)}: ${file}`).join("\n") + "\n\n" +
          t("Create an encrypted backup first?") + "\n\n" + t("OK = back up now (then click Uninstall again)") + "\n" +
          t("Cancel = continue WITHOUT a backup"));
        if (backFirst) { $("lw-msg").textContent = t("A backup needs the passphrase: unlock first, then use Uninstall in Settings."); return; }
      }
      // Row 1288: no plan here: the virtualenv goes only from the app's own install folder
      let msg = t("UNINSTALL: remove the desktop launchers and the virtualenv if it is the app's own, then stop the server.");
      // Row 1288: no preview here, and the server keeps a folder that is not the app's own install: say only what it will do
      if (removeFolder) msg += "\n" + t("The app folder is deleted only if it is the app's own install folder.");
      if (wipeData) msg += "\n" + t("Also WIPE your data and keys — IRREVERSIBLE.") + "\n\n" +
        t(_LIBRARY_ELSEWHERE) +
        "\n\n" + t(_BROWSER_LINE);
      else msg += "\n" + t("Your data is KEPT.");
      msg += "\n\n" + t("The exact folders cannot be listed while the app is locked.");  // the app lists them; locked, the preview is refused
      if (!confirm(msg + "\n\n" + t("Continue?"))) return;
      const want = wipeData ? "WIPE" : "UNINSTALL";
      if (prompt(want === "WIPE" ? t("To confirm, type WIPE in capitals:") : t("To confirm, type UNINSTALL in capitals:")) !== want) {
        $("lw-msg").textContent = t("Uninstall cancelled."); return; }
      btn.disabled = true; $("lw-msg").textContent = "";
      try {
        const r = await post("/api/safety/uninstall", { confirm: true, mode }, await _actionHeaders());
        const note = (Array.isArray(r.note_parts) && r.note_parts.length)
          ? r.note_parts.map((p) => tfl(p.i18n, p.vars || {})).join(" ") : (r.note || "");
        if (!r.scheduled) { $("lw-result").textContent = note || t("Nothing to remove."); btn.disabled = false; return; }
        if (wipeData) _lockWipePageStorage();
        showUninstalling(t("Uninstalling — the app is stopping.") + (note ? " " + note : ""));
      } catch (e) { _lockWipeFailed("Uninstall failed: {error}", e); btn.disabled = false; }
    }

    // Row 1021 (R1062): the server's refusals at a start asked to encrypt, in the page's language. The two with a store or a
    // size in them are read back into their parts (as the app's own ooServerText does for the Settings refusals); the rest are
    // whole sentences, translated as they are.
    function atStartText(msg) {
      const s = String(msg || "");
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const store = (lab) => (lab === "Corpus" || lab === "Custody log" || lab === "Anchor book") ? t(lab) : lab;
      const room = /^Not enough free space to encrypt the store "(.+?)" at this start: it needs about (\S+ \S+) \(two copies of the store and its write-ahead log\), only (\S+ \S+) free on its drive\. Nothing was changed for this store\.$/.exec(s);
      if (room) return tf("Not enough free space to encrypt the store “{store}” at this start: it needs about {needed} (two copies of the store and its write-ahead log), only {free} free on its drive. Nothing was changed for this store.", { store: store(room[1]), needed: room[2], free: room[3] });
      const quiet = /^(.+?) was not encrypted at this start: the app could not prove that nothing else in it had the file open, so it stays as it is$/.exec(s);
      if (quiet) return tf("{name} was not encrypted at this start: the app could not prove that nothing else in it had the file open, so it stays as it is", { name: "\u2068" + quiet[1] + "\u2069" });
      const notRead = /^The store "(.+?)" was not encrypted at this start: whether its drive has the free space it needs could not be checked \((.+?)\)\. Nothing was changed for this store\.$/.exec(s);
      if (notRead) return tf("The store “{store}” was not encrypted at this start: whether its drive has the free space it needs could not be checked ({reason}). Nothing was changed for this store.", { store: store(notRead[1]), reason: t(notRead[2]) });
      // R1062 as amended 2026-12-19: a refusal at the library's quiet point is its reason, then what happened to the request
      // (then, if the open failed too, the open's own words): each sentence a key of its own
      const lead = AT_START_SENTENCES.find((k) => s.startsWith(k + " "));
      if (lead) return t(lead) + " " + atStartText(s.slice(lead.length + 1));
      return t(s);
    }
    // The server's fixed sentences of a refusal at the quiet point (src/database/encrypt_tool.py AT_START_*), word for word
    const AT_START_REASONS = [
      "The library was not encrypted at this start: another program has it open, or wrote to it during the encryption; close that program first. It stays unencrypted and opens as usual.",
      "The library was not encrypted at this start: the changes left in its write-ahead log by an earlier stop could not be saved into it first. It stays unencrypted and opens as usual.",
      "The library was not encrypted at this start: a quick check of its integrity found a problem. It stays unencrypted and opens as usual.",
      "The library was not encrypted at this start: it could not be opened for the checks that come first (it may be read-only, or its drive may have failed). It stays unencrypted and opens as usual.",
      "The library was not encrypted at this start: a rollback journal left by an earlier stop lies beside it, which this step does not replay. It stays unencrypted and opens as usual.",
    ];
    const AT_START_SENTENCES = AT_START_REASONS.concat([
      "The request was removed: ask again from Settings once this is resolved.",
      "The request to encrypt at start could not be removed, so the next start asks again.",
    ]);

    // Row 1021: an encryption at start that could not open its library said why (the start-up status); a reload is told the same
    async function _sayStartError() {
      try {
        const st = await (await fetch("/api/system/startup-status")).json();
        if (st && st.state === "error" && st.error) $("msg").textContent = t(String(st.error));
      } catch (_e) { /* nothing to add */ }
    }

    async function boot(legalAnswered) {
      try {
        const s = await (await fetch("/api/system/lock-state")).json();
        if (s.state === "fresh") { showLanguageStep(); return; }  // first launch: language first
        // Row 1470: the documents changed since they were accepted here. Asked before the library opens, except while an
        // encryption already runs (that one is waited for, and "/" asks afterwards).
        if (!legalAnswered && !s.encrypting && await legalUpdatePending()) {
          await showLegalStep((window.OOI18N && OOI18N.current) ? OOI18N.current() : "en", true);
          return;
        }
        // Row 1021 (R1062): a plaintext library this start was asked to encrypt; nothing is open until the answer
        if (s.state === "encrypt-at-start" && s.encrypting) { await _afterAtStartFailure(""); return; }  // the run goes on: wait it out
        if (s.state === "encrypt-at-start") $("as-other-name").classList.toggle("hidden", !s.other_names);  // row 1505 (3)
        if (s.state === "encrypt-at-start") { $("view-at-start").classList.remove("hidden"); openAt($("as-pw1")); return; }
        if (s.state !== "locked") {
          // Row 1076: an unlocked store is opened in the background at start, and the app sends "/" here meanwhile. Show the
          // same progress the unlock shows, and enter the app the moment the store is queryable.
          let st = null;
          try { st = await (await fetch("/api/system/startup-status")).json(); } catch (e) { st = null; }
          if (st && !st.queryable && (st.state === "running" || st.state === "error")) { waitReadyThenEnter(false, true); return; }
          if (legalAnswered) { location.replace("/" + location.search); return; }  // it is open already, and "/" sent us here
        }
        const view = s.state === "locked" ? "view-unlock" : "view-open";
        // R821: "encrypted" only on this installation's record naming this very file; a header alone only looks encrypted
        // both sentences are static text the page's own translation pass covers; boot only picks which one shows
        if (view === "view-unlock" && s.at_rest_claim === "encrypted" && $("unlock-claim") && $("unlock-claim-encrypted")) {
          $("unlock-claim").classList.add("hidden");
          $("unlock-claim-encrypted").classList.remove("hidden");
        }
        $(view).classList.remove("hidden");
        if (view === "view-unlock") {
          await _sayStartError();
          openAt($("pw"));
        }
      } catch (e) { $("view-unlock").classList.remove("hidden"); }
    }

    // After a successful unlock/create the server opens the corpus (init_db, run
    // synchronously in the unlock request) and then finishes best-effort upkeep
    // (search stats, catalog seed-dedup, counts, cache warm) in a BACKGROUND thread,
    // reporting progress at /api/system/startup-status. We enter the Console as soon
    // as the server says the corpus is `queryable` — NOT after the whole upkeep — so
    // unlock feels instant on a large encrypted corpus (field report: "unlocking takes
    // ages" while CPU/SSD sat idle waiting on that serial best-effort work). The app is
    // fully usable meanwhile; the upkeep finishes behind the scenes.
    // Q725 = a: the Wikipedia lane's first-run wizard is "reachable from unlock.html
    // AND #set-wikipedia". It is reachable from here by HANDING OFF rather than by
    // being duplicated: this page runs BEFORE the corpus is open, so it cannot read
    // or write a lane setting, and a second copy of the wizard living here would be
    // a second copy to keep in step with the rulings. A fresh corpus enters the app
    // at "/?wikiwizard=1" and the app opens the dialog once; an ordinary unlock
    // enters at "/" exactly as before, because an operator who has already answered
    // must not be asked again on every launch.
    async function waitReadyThenEnter(fresh, keepQuery) {
      // Row 1076: a deep link sent here while the store opened (for example "/?corpus=...") enters the app with its query.
      const dest = fresh ? "/?wikiwizard=1" : (keepQuery && location.search ? "/" + location.search : "/");
      ["view-unlock", "view-create", "view-open", "view-at-start"].forEach((v) => $(v).classList.add("hidden"));
      $("view-preparing").classList.remove("hidden");
      const phaseEl = $("prep-phase");
      const PHRASES = {
        "opening the database": t("opening the database"),
        "refreshing search statistics": t("refreshing search statistics"),
        "loading the source catalog": t("loading the source catalog"),
        "counting your corpus": t("counting your corpus"),
      };
      for (let i = 0; i < 3600; i++) {  // generous cap — schema self-heal on a first upgrade boot may take a moment
        let s;
        try { s = await (await fetch("/api/system/startup-status")).json(); }
        catch (e) { s = null; }
        if (s && s.phase) phaseEl.textContent = PHRASES[s.phase] || s.phase;
        if (s && s.state === "error" && !s.queryable) {
          // Row 1076: the store could not be opened at start; polling on would only wait out the cap
          phaseEl.textContent = t("The database could not be opened. Restart the app; the diagnostics log names the step.");
          // Row 1021: an encryption at start that could not open its library dropped the key: the lock screen opens it
          const ls = await _lockState();
          if (ls && ls.state === "locked" && s.error) {
            $("view-preparing").classList.add("hidden");
            $("msg").textContent = t(String(s.error));
            $("view-unlock").classList.remove("hidden");
          }
          return;
        }
        // Enter as soon as the corpus is queryable (or fully ready) — the upkeep
        // keeps running in the background; nothing the app does needs it finished.
        if (s && (s.queryable || s.state === "ready")) { location.replace(dest); return; }
        await new Promise((r) => setTimeout(r, 300));
      }
      location.replace(dest);  // fail-open: enter anyway rather than trap the user
    }

    // Honest elapsed-time clock (E3 / P0.4 UI half). The unlock POST runs init_db
    // SYNCHRONOUSLY (schema self-heal + one-time migrations + index builds + WAL
    // recovery) BEFORE it returns, so on a first unlock after an upgrade the button
    // could sit pending for minutes with NO feedback (the 981 s field case was exactly
    // this, invisible). We show the preparing view + a ticking elapsed clock the MOMENT
    // the passphrase is submitted — never a fabricated percent, just real elapsed time
    // and the honest one-time-migration explanation.
    // What the passphrase check is doing when a large log is being recovered (rank 5, phase 0).
    // The check runs inside the unlock POST and the app is still locked while it does, so this
    // polls the one progress path a locked app serves; the sentence carries numbers the server
    // measured -- the log's size, and this machine's own last recovery as the basis of the
    // estimate -- and says so when there is no earlier measurement rather than inventing one.
    function _recSize(bytes) {
      const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, o) => s.replace("{n}", () => o.n));
      let v = Number(bytes), i = 0;
      if (bytes == null || !isFinite(v)) return "\u2014";
      while (v >= 1024 && i < 3) { v /= 1024; i++; }
      const num = v.toFixed(i === 0 || v >= 100 ? 0 : 1);
      const key = i === 0 ? "{n} B" : i === 1 ? "{n} KB" : i === 2 ? "{n} MB" : "{n} GB";
      return "\u2068" + TF(key, { n: num }).replace(/ /g, "\u00a0") + "\u2069";
    }
    function _recClock(sec) {
      const s = Math.max(0, Math.round(Number(sec) || 0));
      return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
    }
    function recoveryLines(p) {
      if (!p || !p.active) return [];
      const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, o) => s);
      const lines = [TF("Applying up to {size} of writes the last session had not yet moved into your database. Nothing is downloaded.",
        { size: _recSize(p.wal_bytes) })];
      const b = p.basis;
      if (p.eta_s != null && b && Number(b.wal_bytes) > 0 && Number(b.seconds) > 0) {
        lines.push(TF("Last time on this machine, {past_size} took {past_time}, so this should take about {eta_time}.",
          { past_size: _recSize(b.wal_bytes), past_time: _recClock(b.seconds), eta_time: _recClock(p.eta_s) }));
        if (Number(p.elapsed_s) > Number(p.eta_s))
          lines.push(t("That estimate has passed; the step is still running."));
      } else {
        lines.push(t("There is no earlier measurement on this machine to compare with. A large log can take several minutes."));
      }
      return lines;
    }
    let _recTimer = null;
    function _stopRecoveryPoll() {
      if (_recTimer) { clearInterval(_recTimer); _recTimer = null; }
      const box = $("prep-recovery");
      if (box) box.classList.add("hidden");
    }
    function _startRecoveryPoll() {
      _stopRecoveryPoll();
      let busy = false;
      const poll = async () => {
        if (busy) return;
        busy = true;
        try {
          const lines = recoveryLines(await (await fetch("/api/system/unlock-progress")).json());
          const box = $("prep-recovery");
          if (!box || _recTimer === null) return;
          if (!lines.length) { box.classList.add("hidden"); return; }
          $("prep-rec-1").textContent = lines[0];
          $("prep-rec-2").textContent = lines.slice(1).join(" ");
          box.classList.remove("hidden");
        } catch (e) { /* the elapsed clock still runs; a missed poll only skips a sentence */ }
        finally { busy = false; }
      };
      _recTimer = setInterval(poll, 1000);
      poll();
    }

    let _prepTimer = null, _prepStart = 0, _prepPriorView = null;
    function _stopPrep() { if (_prepTimer) { clearInterval(_prepTimer); _prepTimer = null; } }
    function _startPrep(priorView) {
      // Remember which view was on-screen before we hide it (inferable from which
      // button was clicked -- go() passes it), so a thrown error can re-show THAT
      // exact view instead of leaving the whole form -- and the error message
      // trapped inside it -- hidden forever (LC-VIEW-HIDDEN-ON-ERROR).
      _prepPriorView = priorView || null;
      ["view-unlock", "view-create", "view-open", "view-at-start"].forEach((v) => $(v).classList.add("hidden"));
      $("view-preparing").classList.remove("hidden");
      _prepStart = Date.now();
      const el = $("prep-elapsed");
      _stopPrep();
      const tick = () => {
        const s = Math.max(0, Math.floor((Date.now() - _prepStart) / 1000));
        const mm = String(Math.floor(s / 60)).padStart(2, "0");
        const ss = String(s % 60).padStart(2, "0");
        if (el) el.textContent = t("Elapsed") + " " + mm + ":" + ss;
      };
      tick();
      _prepTimer = setInterval(tick, 1000);
    }

    let _answerWaits = false;  // "Start without encrypting" is sent and not answered yet
    async function go(btn, fn) {
      btn.disabled = true;
      // Show the preparing view + elapsed clock NOW, before the (possibly multi-minute)
      // synchronous init_db that runs inside fn() -- but tell _startPrep which view is
      // being hidden (btn.id says which form this is) so a failure can restore it.
      _startPrep(btn.id === "btn-unlock" ? "view-unlock" : "view-create");
      if (btn.id.startsWith("btn-at-start")) _prepPriorView = "view-at-start";  // row 1021: a failure re-shows the start page
      _startRecoveryPoll();
      // Row 1021: at a start asked to encrypt, the library is neither unlocked nor encrypted yet while this runs: said as it is
      const atStart = btn.id === "btn-at-start" || btn.id === "btn-at-start-skip";
      if ($("prep-unlocked")) $("prep-unlocked").classList.toggle("hidden", atStart);
      if (btn.id === "btn-at-start") $("prep-phase").textContent = t("encrypting the library; the app is unavailable until this ends");
      if (btn.id === "btn-at-start-skip") $("prep-phase").textContent = t("opening the database");
      // an encryption answered in another window holds this answer back until it ends: said as what it is while it runs
      _answerWaits = btn.id === "btn-at-start-skip";
      const watch = async () => {
        while (_answerWaits) {
          const ls = await _lockState();
          if (_answerWaits && ls) $("prep-phase").textContent = t(ls.encrypting ? "encrypting the library; the app is unavailable until this ends" : "opening the database");
          await _sleep(1000);
        }
      };
      watch();
      try { await fn(); _answerWaits = false; _stopRecoveryPoll(); await waitReadyThenEnter(btn.id === "btn-create"); }
      catch (e) {
        _answerWaits = false;
        _stopRecoveryPoll();
        _stopPrep();
        const box = btn.id === "btn-unlock" ? $("msg") : (btn.id === "btn-create" ? $("msg2") : $("as-msg"));
        // e.message is the backend's raw detail string ("passphrases do not match",
        // "use at least 8 characters") -- run it through t() so it renders in the
        // user's chosen language like every other string on this page.
        box.textContent = e.message ? t(e.message) : t("Wrong passphrase — try again.");
        if (box.id === "as-msg" && e.message) box.textContent = atStartText(e.message);  // row 1021: read back into its parts
        // Row 590 (R889): beside EVERY failed unlock, the same line in the same place, whatever the failure and whatever the store:
        // it reads nothing from the store or the response, so seeing it tells nobody whether an erase happened (R820/R823).
        if (btn.id === "btn-unlock") {
          const erased = $("msg-erased");
          erased.textContent = t("If this database was erased, no passphrase will open it.");
          erased.classList.remove("hidden");
        }
        btn.disabled = false;
        // A failed prepare-wait shouldn't leave the user stuck on the preparing view --
        // re-show whichever view _startPrep() hid so the form (and the now-visible
        // error inside it) reappears, instead of a blank page.
        $("view-preparing").classList.add("hidden");
        if (_prepPriorView) $(_prepPriorView).classList.remove("hidden");
        // a library that could not be proven quiet stays so for this process (the server refuses again): disabled on this page
        if (btn.id === "btn-at-start" && /could not prove that nothing else in it had the file open/.test(String(e.message || ""))) btn.disabled = true;
        if (atStart) await _afterAtStartFailure(box.textContent, btn.id === "btn-at-start", e.status, String(e.message || ""));
        // the start page is back: Enter tries the same answer again, never the form's
        if (btn.id === "btn-at-start-skip" && !btn.disabled && !$("view-at-start").classList.contains("hidden")) btn.focus({ preventScroll: true });
        // The notice stands above the form: the answer is shown, not left below a small window. Not on the start page, where "Start without
        // encrypting" is right under "Encrypt now" and acts on one click: that page does not move under the pointer.
        if (!atStart && $("data-scope-notice")) box.scrollIntoView({ block: "nearest" });
      }
    }

    // Row 1021: after a failed answer at a start asked to encrypt, the start page is shown again only while the server says this
    // start still waits for the answer. While the encryption runs (the connection dropped, a reload) the page waits for it to end;
    // then it shows what is true: the lock screen, the app (encrypted with the passphrase typed here), or the restart words.
    const _sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    async function _lockState() {
      try { return await (await fetch("/api/system/lock-state")).json(); } catch (_e) { return null; }
    }
    async function _waitOutTheRun(s) {
      if (!s || s.state !== "encrypt-at-start" || !s.encrypting) return s;
      _startPrep("view-at-start");
      if ($("prep-unlocked")) $("prep-unlocked").classList.add("hidden");
      $("prep-phase").textContent = t("encrypting the library; the app is unavailable until this ends");
      for (let misses = 0; ;) {
        await _sleep(2000);
        const next = await _lockState();
        if (!next) { if (++misses < 15) continue; s = null; break; }  // a dropped poll is not the end of the run
        misses = 0;
        s = next;
        if (!(s.state === "encrypt-at-start" && s.encrypting)) break;
      }
      _stopPrep();
      $("view-preparing").classList.add("hidden");
      return s;
    }
    // ``status``: the server's answer to this page's own request (none when it was dropped on the way); ``raw``: its words as sent
    let _encryptUnanswered = false;  // an "Encrypt now" of this page went without an answer: it may be the one that ran
    // refused before anything ran: the passphrase typed in this page was not used
    const _NOT_USED = ["this start was not asked to encrypt", "passphrases do not match"];
    async function _afterAtStartFailure(words, sentEncrypt, status, raw) {
      const answered = !!status;
      if (sentEncrypt && !answered) _encryptUnanswered = true;
      const s = await _waitOutTheRun(await _lockState());
      if (!s || s.state === "encrypt-at-start") { $("view-at-start").classList.remove("hidden"); return; }
      for (const id of ["as-pw1", "as-pw2"]) { if ($(id)) $(id).value = ""; }  // the answer is over: the typed passphrase leaves the page
      $("view-at-start").classList.add("hidden");
      let st = null;
      try { st = await (await fetch("/api/system/startup-status")).json(); } catch (_e) { st = null; }
      const why = st && st.state === "error" && st.error ? t(String(st.error)) : "";
      const said = (answered && words) || why || words;
      // a 403 or a 503 comes from the gates before the answer is read (the action token, the opening of the library)
      const notUsed = _NOT_USED.includes(raw) || status === 403 || status === 503;
      // Opus read B of #2744: this page's own "Encrypt now" that was refused while another window answered: never told that
      // ITS passphrase was used
      const elsewhere = !!sentEncrypt && notUsed && !_encryptUnanswered;
      const nowEncrypted = () => (elsewhere
        ? t("This start was answered in another window: the library is now encrypted with the passphrase typed there, not the one typed here. Keep that one: it is required at every start.")
        : sentEncrypt  // its own run, or another window's right after this one was refused: true for both
          ? t("The library is now encrypted. Keep the passphrase it was encrypted with: it is required at every start.")
          : t("The library is now encrypted with the passphrase typed at this start: keep it, it is required at every start."));
      if (s.state === "locked") {
        // the library was plaintext at this start, and is not any more: said first, unless the server's own words say it (another window's
        // run can have followed a refusal of this one, whose "nothing was changed" is no longer true)
        $("msg").textContent = String(raw || "").startsWith("The library is now encrypted") ? said
          : nowEncrypted() + (String(raw || "").startsWith("a country-form migration") ? " " + said : "");
        $("view-unlock").classList.remove("hidden");
        openAt($("pw"));
        return;
      }
      const opened = !!st && st.state !== "error";
      const unknown = !st;  // the status could not be read: neither "opened" nor "failed" is said
      if (s.state === "unlocked-encrypted" && (opened || unknown)) {
        _startPrep(null);
        $("prep-phase").textContent = t("opening the database");
        // a request of this page that was dropped on the way cannot tell whose passphrase was used: said without claiming it
        await sayBeforeEntering(nowEncrypted());
        await waitReadyThenEnter(false);
        return;
      }
      if (opened || unknown) {
        // started without encrypting: the app opens; an "Encrypt now" of this page that met a start answered elsewhere is told so
        // R1062 as amended 2026-12-19: this page's own "Encrypt now" refused at the library's quiet point: the request was removed
        // and the library opened unencrypted; its words say why (they are the answer this page was given)
        if (sentEncrypt && opened) { _startPrep(null); $("prep-phase").textContent = t("opening the database"); const refused = AT_START_REASONS.some((k) => String(raw || "").startsWith(k));
          await sayBeforeEntering(elsewhere ? t("The library was not encrypted: this start was answered elsewhere, without encrypting.")
            : refused ? words : t("The library was not encrypted at this start; it opens unencrypted.")); }
        await waitReadyThenEnter(false);
        return;
      }
      // the request is gone and the library did not open: only the words that say so stay on the page (restart, or the migration)
      $("view-at-start").classList.remove("hidden");
      for (const el of Array.from($("view-at-start").children)) { if (el.id !== "as-msg") el.classList.add("hidden"); }
      for (const id of ["btn-at-start", "btn-at-start-skip", "as-pw1", "as-pw2", "as-consent"]) { if ($(id)) $(id).disabled = true; }
      if ($("as-msg")) $("as-msg").textContent = said;
    }

    // The two submit actions, shared by the buttons' click and Enter in the fields: Enter used to
    // call btn.click(), which makes an UNTRUSTED click the guard below now drops (R673).
    const doUnlock = (btn) => go(btn, () => post("/api/system/unlock", { passphrase: $("pw").value }));
    const doCreate = (btn) => go(btn, () => post("/api/system/create-db",
      { passphrase: $("pw1").value, confirm: $("pw2").value }));
    // Row 1021 (R1062): the two answers at a start asked to encrypt, sent from this page with the per-start token (a page of
    // another site cannot choose the passphrase, or start the app unencrypted, for the operator).
    // What the run left to say before the app opens (the library is encrypted now, stores still unencrypted, a request that could not
    // be removed): it stays on the page until the person goes on (row 1604), because it can name a passphrase that must be kept.
    const sayBeforeEntering = async (words) => {
      const el = $("prep-unlocked");
      if (!el || !words) return;
      _stopPrep();
      _stopRecoveryPoll();
      for (const id of ["as-pw1", "as-pw2"]) if ($(id)) $(id).value = "";  // the answer is over: no typed passphrase waits in the page
      // nothing is running while the page waits for the person: the heading, the clock and the rest that say so go
      for (const x of Array.from($("view-preparing").children)) if (x.id !== "prep-unlocked") x.classList.add("hidden");
      el.textContent = words;
      el.classList.remove("hidden");
      const b = document.createElement("button");
      b.id = "prep-continue"; b.type = "button"; b.textContent = t("Continue");
      b.disabled = true;  // for a moment: the second click of a double click on the button before it is not an answer
      setTimeout(() => { b.disabled = false; }, 1000);
      el.after(b);
      el.tabIndex = -1;
      el.focus();  // the sentence, not the button: read out first, and a key still held down does not pass it
      await new Promise((go) => b.addEventListener("click", (ev) => { if (ev.isTrusted === true) go(); }));
      b.disabled = true;
      // by "/" and not by this page's own wait: hours may have passed, and "/" leads to the app, its lock screen or the opening in progress
      location.replace("/");
      await new Promise(() => {});
    };
    const partialWords = "The library is now encrypted with this passphrase and stays open with it: keep the passphrase, it is required at every start. Some other stores could not be encrypted yet and are still unencrypted; they are finished at the next unlock, or press the encrypt button again now. Settings shows which.";
    const doAtStart = (btn) => {
      if (!$("as-consent").checked) { $("as-msg").textContent = t("Tick the consent box first."); return; }
      return go(btn, async () => {
        const r = await post("/api/system/encrypt-at-start",
          { passphrase: $("as-pw1").value, confirm: $("as-pw2").value, consent: true }, await _actionHeaders());
        // the run is over: never "encrypting" beside what it left
        const named = Object.values((r && r.reports) || {}).some((x) => x && x.other_names > 0);  // row 1505 (3): said again
        const keyLeft = "A signing key could not be encrypted and is still stored in plain form. It still works, and the app tries again at the next unlock.";
        const keysLeft = (((r && r.reports) || {})["signing keys"] || {}).left || [];  // row 1497: a key that is still in plain form
        if (r && (r.partial || named || keysLeft.length)) {
          $("prep-phase").textContent = t("opening the database");
          // row 1505: a store whose link leads nowhere is not finished by waiting; the server's fixed words say what to do
          const why = ["One of the app's database files is a link that does not lead to an ordinary file, so that database was not encrypted or changed. Put the real file in place of the link, with the app closed, then try again.",
            "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. Try again when nothing else is changing the app's files.",
            "A database file, or a link to it, was replaced while the app was encrypting it, so it was not encrypted. Its write-ahead log was already removed, so the unencrypted copy made just before (pre-encrypt-…) is the complete copy. Try again when nothing else is changing the app's files."]
            .filter((w) => String(r.partial || "").includes(w)).map((w) => t(w));
          if (keysLeft.length || String(r.partial || "").includes(keyLeft)) why.push(t(keyLeft));
          await sayBeforeEntering([r.partial ? t(partialWords) : "", ...why, named ? t("Another name on this disk (a hard link) still leads to the unencrypted file of one of your databases. Delete that other name yourself.") : ""].filter(Boolean).join(" "));
        }
      });
    };
    const doAtStartSkip = (btn) => go(btn, async () => {
      const r = await post("/api/system/encrypt-at-start/skip", {}, await _actionHeaders());
      _answerWaits = false;
      if (r && r.request_removed === false) await sayBeforeEntering(t("The request to encrypt at start could not be removed, so the next start asks again."));
    });

    document.addEventListener("click", (ev) => {
      if (ev.isTrusted !== true) return;  // R673: a script's el.click() or dispatchEvent takes no step, as in oo-on (R443)
      const id = ev.target.id;
      if (id === "lw-panic") { lockPanic(ev.target); return; }
      if (id === "lw-uninstall") { lockUninstall(ev.target); return; }
      if (id === "btn-unlock") doUnlock(ev.target);
      if (id === "btn-create") doCreate(ev.target);
      if (id === "btn-at-start") doAtStart(ev.target);
      if (id === "btn-at-start-skip") doAtStartSkip(ev.target);
      // --- data-location step ---
      if (id === "dl-default" || id === "dl-custom")
        $("dl-custom-box").classList.toggle("hidden", !$("dl-custom").checked);
      if (id === "hs-continue") historyToDataLocation();
      if (id === "dl-check") dlCheck();
      if (id === "dl-continue") dlContinue(ev.target);
      if (id === "dl-stop")
        post("/api/system/shutdown", { confirm: true }).catch(() => {});

      // --- legal step ---
      if (id === "lg-download")
        window.location = "/api/legal/download?lang=" + encodeURIComponent(_legalLang);
      if (id === "lg-accept") {
        const b = ev.target; b.disabled = true; $("lg-msg").textContent = "";
        post("/api/legal/consent", { version: _legalVersion })
          .then(() => { if (_legalUpdate) legalUpdateDone(); else legalToHistory(); })
          .catch((e) => { $("lg-msg").textContent = e.message; b.disabled = false; });
      }
      if (id === "lg-later") {
        const b = ev.target; b.disabled = true; $("lg-msg").textContent = "";
        post("/api/legal/consent/later", {})
          .then(() => legalUpdateDone())
          .catch((e) => { $("lg-msg").textContent = e.message; b.disabled = false; });
      }
      if (id === "lg-decline") { $("lg-decline-panel").classList.remove("hidden"); $("lg-decline-input").focus(); }
      if (id === "lg-decline-cancel") {
        $("lg-decline-panel").classList.add("hidden");
        $("lg-decline-input").value = ""; $("lg-decline-confirm").disabled = true; $("lg-msg").textContent = "";
      }
      if (id === "lg-decline-confirm") {
        const b = ev.target; b.disabled = true; $("lg-msg").textContent = "";
        post("/api/legal/decline", { confirm: true, word: $("lg-decline-input").value.trim() },
          { "X-OO-Action-Token": _legalDeclineToken })
          // row 1290: what the uninstall removes and keeps, said in the page's language (the keyed sentences, as the lock-screen
          // uninstall says them), the English note only when there are none
          .then((r) => showUninstalling((r && Array.isArray(r.note_parts) && r.note_parts.length
            ? r.note_parts.concat(Array.isArray(r.overwrite_limit_parts) ? r.overwrite_limit_parts : [])
              .map((p) => tfl(p.i18n, p.vars || {})).join(" ") : (r && r.note)) || "Uninstalling — you can close this window."))
          .catch((e) => { $("lg-msg").textContent = (e.status === 403 && _legalRefused) || t(e.message); b.disabled = false; });
      }
    });
    document.addEventListener("change", (ev) => {
      if (ev.target.id === "lg-check") $("lg-accept").disabled = !ev.target.checked;
    });
    document.addEventListener("input", (ev) => {
      if (ev.target.id === "lg-decline-input")
        $("lg-decline-confirm").disabled = ev.target.value.trim() !== _legalWord;
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" || ev.isTrusted !== true) return;
      if (ev.repeat) {  // a key held down is one press, for the form and for a button that got the focus meanwhile: the page may have moved on
        if (ev.target && ev.target.closest && ev.target.closest("button")) ev.preventDefault();
        return;
      }
      // Row 1604: Enter on a button is that button's own click (the wipe, "Start without encrypting", Hide) and never also the form's;
      // nor does Enter in the box about a disconnected drive reach the form behind it
      if (ev.target && ev.target.closest && ev.target.closest("button, select, a[href], dialog")) return;
      // a disabled button means a submission is already running: Enter does nothing, as the old .click() did
      const unlockBtn = $("btn-unlock"), createBtn = $("btn-create");
      if (!$("view-unlock").classList.contains("hidden")) { if (!unlockBtn.disabled) doUnlock(unlockBtn); }
      else if (!$("view-create").classList.contains("hidden")) { if (!createBtn.disabled) doCreate(createBtn); }
      else if (!$("view-at-start").classList.contains("hidden")) { const b = $("btn-at-start"); if (!b.disabled) doAtStart(b); }
    });

    boot();
  })();

// "Already unlocked" -> the Console (was an inline onclick; Q1127 = a).
(function () {
  var b = document.getElementById("open-console");
  if (b) b.addEventListener("click", function () { location.replace("/"); });
})();
