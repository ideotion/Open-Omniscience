/* app-backup.js — backup, restore, uninstall

   The unified export/import dialogs and their progress views, folder and volume
   backups, fetch mode, at-rest encryption, and the uninstall flow.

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
    // The dated export folder THIS export is writing into (R5; Q210-Q213). Allocated
    // ONCE per run by the server and then handed to BOTH phases, because a name computed
    // separately in each phase would give two folders whenever an export crosses a minute
    // boundary -- and neither of them would be the one the panel names. Also what a RESUME
    // must go back to: re-reading the destination box would allocate a SECOND folder and
    // orphan the paused one, which is the resumable-job class of defect where the extra
    // state quietly drops on the way back in.
    let _uxExportDir = null;
    //: The facts the completion panel last drew, so a language switch can redraw them.
    let _uxExportFacts = null;
    document.addEventListener("oo:langchange", () => {
      // Only when a panel is actually on screen: re-rendering into a hidden host would
      // resurrect a previous export's panel the next time the dialog opens.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The checklist's counts too (R10), while the export dialog is open.
      const dlg = document.getElementById("ux-export");
      if (dlg && dlg.open && _uxInv) _uxPaintInventory(_uxInv, t, true);
      const host = document.getElementById("ux-summary");
      if (!host || !host.innerHTML || !_uxExportFacts) return;
      _uxRenderExportPanel(_uxExportFacts, t);
    });

    async function openUnifiedExport() {
      const dlg = document.getElementById("ux-export");
      document.getElementById("ux-progress").textContent = "";
      const sum = document.getElementById("ux-summary");
      if (sum) sum.innerHTML = "";
      _uxExportFacts = null;
      _uxWatchGen++;  // R701: an earlier watcher of this dialog stops drawing; the reopen re-attaches ONE
      document.getElementById("ux-run").disabled = false;
      dlg.showModal();
      await _uxLoadInventory();
      _uxShowLastCompletedExportSummary();  // best-effort; never blocks opening the dialog
    }

    // The dated folder of the last export this browser started (R701), kept so the panel
    // reopened after an APP RESTART can name it: the export job lives in the server
    // process, so a restart forgets it, and its folder's request record is then the only
    // thing that knows a phase is unfinished. A convenience only -- read back solely to
    // offer «Resume export» for a folder whose record names an unfinished phase.
    function _uxRememberExportDir(dir) {
      try { if (dir) localStorage.setItem("oo.export.lastDir", String(dir)); } catch (_e) { /* storage may be unavailable */ }
    }
    function _uxLastExportDir() {
      try { return localStorage.getItem("oo.export.lastDir") || null; } catch (_e) { return null; }
    }

    // Mirrors _uxShowLastCompletedSummary() for the Import dialog (audit finding
    // 2026-07-17): a large export runs for hours, so the tab is very likely closed or
    // reloaded before it finishes. R701: the export is ONE server-side job, so this reads
    // ITS status and nothing else. A running export is RE-ATTACHED (its phase and progress
    // drawn, and the dialog finishes it as a straight run would); a paused one gets its
    // Resume button back; a finished one its completion panel. After an app restart the
    // job knows nothing (it never restarts on its own: that would need the passphrase),
    // and the last folder's request record is read instead -- «Resume export» is offered
    // when it names an unfinished phase.
    async function _uxShowLastCompletedExportSummary() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const prog = document.getElementById("ux-progress");
      const bar = document.getElementById("ux-bar");
      const pauseBtn = document.getElementById("ux-pause");
      let s = null;
      try { s = await api("/api/backup/export/status"); } catch (e) { s = null; /* best-effort */ }
      // "stopping" is live too: a pause asked of the corpus phase lands only between volumes,
      // so it can last minutes, and the export is still writing into its folder meanwhile.
      if (s && (s.state === "running" || s.state === "stopping")) {
        _uxExportDir = s.dest || null;
        _uxPhase = s.phase || null;
        if (s.requested) _uxExportIncluded = { corpus: !!s.requested.corpus, blobs: (s.requested.categories || []).slice() };
        _uxWatchExport(document.getElementById("ux-run"));
        return;
      }
      const live = !!(s && s.dest && s.state && s.state !== "idle");
      const dest = live ? s.dest : _uxLastExportDir();
      if (!dest) return;
      // Recover the folder BEFORE the branch: a PAUSED export resumed after a page reload
      // must re-enter the folder it paused in (the server resumes it there; never a second one).
      _uxExportDir = dest;
      if (live && s.state === "paused") {
        // Audit finding 2026-07-17 (M8): the reopened dialog gets a real Resume button,
        // through the SAME helper a mid-run pause uses. _uxPhase says whether the resume
        // needs the passphrase again (the corpus phase) or not (the large-data copy).
        const phase = s.phase || null;
        _uxPhase = phase;
        _uxShowPaused(prog, bar, pauseBtn, t);
        return;
      }
      // dir="ltr": a path is left-to-right data, and inside the Arabic dialog its leading
      // slash was drawn at the far end (J3). The brackets are the LOCALE's, from a keyed
      // frame: welded ASCII ones read "(上次已完成的导出)" in Chinese (J-3).
      const tfb = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      let facts = null;
      try { facts = await api("/api/backup/export-summary?dir=" + encodeURIComponent(dest)); } catch (e) { facts = null; }
      const req = (facts && facts.requested) || {};
      const unfinished = req.phase === "volumes" || req.phase === "folder";
      // A folder remembered only by this browser is shown ONLY to offer its resume: one the
      // job no longer knows and whose record says nothing is left is not "the last export".
      if (!live && !unfinished) return;
      // Row 366: every line here is a render kept by ooLiveHtml, drawn again in the language the operator switches to.
      if (live && (s.state === "failed" || s.state === "cancelled")) {
        ooLiveHtml(prog, () => `<span style="color:var(--err)">${esc(t("Backup failed:"))} ${esc(_uxExportErrorText(s, t("Cancelled.")))}</span>`);
      } else {
        ooLiveHtml(prog, () => `<b>${esc(t("Backup complete →"))}</b> <span dir="ltr" style="overflow-wrap:anywhere">${esc(dest)}</span> ${esc(tfb("({text})", { text: t("last completed export") }))}`);
      }
      if (!facts) return;
      try {
        // J2: the job writes BACKUP_SUMMARY.md when it completes. Should the file still
        // be missing (that write failed), ask for it once more here, and if that fails too
        // the panel NAMES the missing file rather than reading as if one were there.
        if (!facts.summary_path && live && s.state === "done") {
          try {
            const w = await api("/api/backup/export-summary", { method: "POST", body: JSON.stringify({ dir: dest }) });
            facts = { ...(w.facts || {}), summary_path: w.summary_path };
          } catch (e) {
            facts = { ...facts, summary_error: String((e && e.message) || e) };
          }
        }
        _uxRenderExportPanel(facts, t);
        // J-1: a folder missing a member the export was asked for is not a completed
        // backup, whatever the job that last wrote into it reported.
        const miss = (facts && facts.missing) || {};
        if ((miss.corpus || (miss.categories || []).length || ((facts && facts.left_out) || {}).count) && !(live && s.state === "failed")) {
          ooLiveHtml(prog, () => `<b>${esc(t("Backup incomplete →"))}</b> <span dir="ltr" style="overflow-wrap:anywhere">${esc(dest)}</span>`);
        }
      } catch (e) { /* best-effort: the completion line stands on its own */ }
    }

    // ONE renderer for the completion panel (R4; Q208 = a). The facts come from
    // /api/backup/export-summary, which is the SAME function BACKUP_SUMMARY.md renders
    // from -- so the screen and the file on the drive cannot disagree about a number.
    // Nothing here is computed from the request the page made; a panel that quoted its
    // own inputs back would report what was asked for, not what happened.
    function _uxRenderExportPanel(facts, t) {
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const host = document.getElementById("ux-summary");
      if (!host || !facts) return;
      // Kept so a live language switch can redraw the SAME facts (the panel is
      // data-i18n-dyn, so the DOM walker will not do it -- deliberately, because the
      // walker would translate the table NAMES, which are data).
      _uxExportFacts = facts;
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const v = facts.volumes || {}, el = facts.elapsed || {}, sch = facts.schema || {};
      const enc = facts.encryption || {};
      const dash = "—";
      const bytes = (n) => (n == null ? dash : humanBytes(n));
      // The UNIT rides inside the frame. The old form put the seconds abbreviation
      // through t() on its own -- ONE character, where --audit-chrome floors at three,
      // so the audit never saw it, and it had no en.json key either: every locale
      // rendered a Latin s for seconds, including the ones that write с, ث or 秒.
      // (Described, not pasted as a call: both i18n scans read RAW SOURCE, so a
      // call-shaped literal in a comment is counted as a live UI string.)
      const secs = (n) => (n == null ? null
        : (n < 90 ? TF("{n} s", {n: n.toFixed(1)}) : TF("{n} min", {n: Math.round(n / 60)})));
      const rows = [];
      const row = (label, value, title) =>
        rows.push(`<div class="row" style="gap:6px;align-items:baseline"><span class="muted" style="min-width:150px"${title ? ` title="${esc(title)}"` : ""}>${esc(label)}</span><span>${value}</span></div>`);

      // 1-2. volumes and the bytes they occupy.
      if (facts.corpus_included) {
        // The count through fmtNum inside ONE keyed frame per number (R10): the raw
        // `String(count)` read "12345" under a French UI and carried no noun of its own.
        const vCount = v.count == null ? dash
          : (v.count === 1 ? tf("{n} volume", { n: fmtNum(v.count, 0) }) : tf("{n} volumes", { n: fmtNum(v.count, 0) }));
        row(t("Encrypted volumes"), `${esc(vCount)} · ${esc(bytes(v.bytes))} ${esc(t("on the drive"))} · ${esc(bytes(v.plaintext_bytes))} ${esc(t("of content"))}`);
        row(t("Parity (corruption recovery)"), esc(v.parity ? t("written") : t("none")));
      } else {
        row(t("Encrypted volumes"), esc(t("none — no corpus was selected for this export")));
      }
      // 3. per-table counts, articles FIRST (the ruled headline unit).
      const tables = facts.tables || [];
      const filled = tables.filter((r) => r.rows > 0);
      const empty = tables.length - filled.length;
      if (tables.length) {
        const cells = filled.map((r) => `<span class="pill" style="margin:0 4px 4px 0"><b>${esc(r.name)}</b> ${esc(fmtNum(r.rows, 0))}</span>`).join("");
        const more = !empty ? ""
          : `<div class="muted" style="font-size:11px">${esc(empty === 1
            ? tf("{n} more table is empty in this backup.", { n: fmtNum(empty, 0) })
            : tf("{n} more tables are empty in this backup.", { n: fmtNum(empty, 0) }))}</div>`;
        row(t("Rows per table"), `<div style="display:flex;flex-wrap:wrap">${cells}</div>${more}`,
            t("The counts the export measured while it streamed the corpus, articles first."));
      }
      // 4. files copied, per category.
      const files = facts.files || [];
      if (files.length) {
        row(t("Files copied"), files.map((c) => `<span class="pill" style="margin:0 4px 4px 0"><b>${esc(c.category)}</b> ${esc(c.files === 1
          ? tf("{n} file", { n: fmtNum(c.files, 0) }) : tf("{n} files", { n: fmtNum(c.files, 0) }))} · ${esc(bytes(c.bytes))}</span>`).join(""));
      } else {
        // Its own key, not the shared "none": the shared one agrees with a feminine noun
        // in French (parité : aucune), and "files" needs the masculine (J9).
        row(t("Files copied"), esc(t("no files")));
      }
      // 5. elapsed -- an unmeasured span says so; it never renders as zero.
      // The hovers here and on Encryption are the server's English sentences, looked up
      // as keys: they are caveats, and a caveat ships x12 (J7). The server strings are
      // pinned as keys in all 12 locales by tests/test_export_folder.py, because the
      // i18n gate cannot see a string that only arrives over the wire.
      // ONE keyed frame per case, so each part reads as a phrase in every locale. The old
      // form set a time (or "not recorded") beside a bare noun, and read "— corpus · not
      // recorded files" in English and "non enregistré fichiers" in French. A part for
      // something this export did not carry is left out rather than drawn as a dash.
      const corpusS = secs(el.corpus_s), filesS = secs(el.files_s);
      const spans = [];
      if (facts.corpus_included) {
        spans.push(corpusS ? tf("{d} for the corpus", { d: corpusS }) : t("not recorded for the corpus"));
      }
      if (files.length) {
        spans.push(filesS ? tf("{d} for the files", { d: filesS }) : t("not recorded for the files"));
      }
      row(t("Elapsed"), esc(spans.length ? spans.join(" · ") : dash),
          el.files_s_reason ? t(el.files_s_reason) : "");
      // 6-9. destination, encryption, schema, app version.
      // A filesystem path is ONE unbreakable token, and the dated folder made it longer:
      // measured at 390px it ran 165px past the viewport with no way to read its end.
      // `anywhere` rather than `break-word` because there is no space to break at.
      // dir="ltr": it is left-to-right data inside a possibly right-to-left panel (J3).
      row(t("Destination"), `<code dir="ltr" style="overflow-wrap:anywhere">${esc(facts.destination || "")}</code>`);
      // corpus_encrypted is the SQLCipher state of the corpus DATABASE FILE inside the
      // volumes -- never whether the corpus is encrypted in this backup, which it always
      // is. The false case says which layer it measures, so it no longer contradicts the
      // note on its own hover (J5).
      row(t("Encryption"),
          esc(enc.corpus_encrypted == null
              ? dash
              : (enc.corpus_encrypted ? t("corpus encrypted at rest inside the backup") : t("corpus database not separately encrypted (the backup's volumes are)"))) +
          (files.length ? ` · ${esc(t("copied files are not encrypted"))}` : ""),
          enc.note ? t(enc.note) : "");
      row(t("Schema version"), esc(`${sch.backup_schema || dash} · ${sch.container || dash} · ${t("database")} ${sch.alembic_rev || dash}`));  // esc(): alembic_rev is read out of a database, not a constant
      row(t("App version"), esc(facts.app_version || dash));
      // 10. the licence lines that apply (Q1008 = a).
      const lic = facts.attribution || [];
      if (facts.attribution_error) {
        // The visible sentence is keyed; the backend's own words (which name the ruling
        // and the tables) ride the hover as technical detail rather than as the caveat --
        // behind a keyed lead, so the hover opens in the reader's language before the
        // server's English detail (W14). In the dialog's error colour, not the toast box (W6).
        row(t("Licences"),
            `<span style="color:var(--err)" title="${esc(tf("The attribution query failed: {detail}", { detail: facts.attribution_error }))}">${esc(t("The attribution lines could not be completed — a licence question is unanswered, so this backup is reported without them."))}</span>`);
      } else if (lic.length) {
        // Each line is the server's English sentence, looked up as a key: a licence line
        // is a caveat about what the reader may do with the data, and a caveat ships x12.
        // tests/test_export_folder.py pins every line the registry can emit as a key in
        // all 12 locales, since the i18n gate cannot see a string that arrives over the
        // wire. dir="auto": a line with no key yet stays English data, and inside an
        // Arabic panel its closing period was drawn at the start of the line (J3).
        row(t("Licences"),
            lic.map((l) => `<div dir="auto" title="${esc(tf("applies because: {signal}", { signal: l.because }))}">${esc(t(l.text))}</div>`).join(""));
      } else {
        row(t("Licences"), `<span class="muted">${esc(t("no attribution line applies to what this backup holds"))}</span>`);
      }

      const verify = facts.verify || {};
      // Red for every not-verified verdict EXCEPT "not held": there the export may well
      // have verified its set, and what is missing is this app's memory of it -- an
      // unknown, which a red box would turn into an alarm about a sound backup.
      // A plain status line in the dialog's own colours (R3): the `.note` class is the
      // floating TOAST box -- its shadow and slide-in animation -- and a verdict inside a
      // dialog is not a toast.
      const verdictCls = verify.state === "verified" ? "" : (verify.state === "not_held" ? "muted" : "");
      const verdictCol = (verify.state === "verified" || verify.state === "reread" || verify.state === "not_held") ? "" : "color:var(--err);";
      // INCOMPLETE (J-1): what this export was asked for and the folder does not hold,
      // read by the server from the request recorded when the folder was made. It leads
      // the panel, above the verify verdict, because a clean "Verified" over a backup
      // missing a member the operator ticked reads as a finished export -- and the
      // missing large-data files get a button that copies them into this same folder.
      const miss = facts.missing || {};
      const owed = miss.categories || [];
      const lost = [];
      if (miss.corpus) lost.push(t("Corpus"));
      if (owed.length) {
        // The inventory's own member list names the tick each category came from, so
        // "models" + "hf_models" read as the one "LLM models" the operator ticked.
        const members = (typeof _uxInv !== "undefined" && _uxInv && _uxInv.members) || [
          { label: "LLM models", categories: ["models", "hf_models"] },
          { label: "Offline maps", categories: ["osm_regions"] },
          { label: "Wikipedia dumps", categories: ["wiki_dumps"] },
        ];
        for (const m of members) {
          if ((m.categories || []).some((c) => owed.includes(c))) lost.push(t(m.label));
        }
        for (const c of owed) {
          if (!members.some((m) => (m.categories || []).includes(c))) lost.push(c);
        }
      }
      const gone = facts.left_out || {};
      if (gone.count) {
        lost.push(tf("{prefix}: {text}", { prefix: t("LLM models"), text: gone.names.join(" · ") }));
        if (gone.count > gone.names.length) lost.push(tf("+ {n} more (not shown)", { n: gone.count - gone.names.length }));
      }
      const reqPhase = (facts.requested || {}).phase;
      const resumable = reqPhase === "volumes" || reqPhase === "folder";
      const incomplete = !lost.length ? ""
        : `<div class="ux-incomplete" style="margin-top:8px;color:var(--err)">` +
          `<b>${esc(tf("Incomplete — requested for this export but not in this folder: {members}", { members: lost.join(" · ") }))}</b>` +
          (gone.count ? `<div style="margin-top:4px">${esc(t("Model files that lie outside the models folder behind a link, or cannot be found or opened, are not copied. To back them up, move the models folder as a whole, link it as a whole, or set it with OLLAMA_MODELS or HF_HUB_CACHE."))}</div>` : "") +
          // R701: «Resume export» when the folder's record names an unfinished phase (the
          // export job's resume cursor); the older copy button for a record that predates it.
          (resumable
            ? `<div style="margin-top:4px"><button type="button" class="secondary" data-ux-complete title="${esc(t("Continues this export in its own folder, from the phase it stopped in. Resuming the corpus backup needs the passphrase above."))}">${esc(t("Resume export"))}</button>`
              + ` <button type="button" class="secondary" data-ux-dismiss title="${esc(t("Cancel this export? Corpus volumes written so far are removed from the folder; large-data files already copied stay."))}">${esc(t("Cancel export"))}</button></div>`
            : owed.length
            ? `<div style="margin-top:4px"><button type="button" class="secondary" data-ux-complete title="${esc(t("Starts the large-data copy into this same folder. The encrypted volumes already in it are not touched."))}">${esc(t("Copy the large-data files now"))}</button></div>`
            : "") +
          `</div>`;
      host.innerHTML = incomplete +
        `<div class="ux-verdict ${verdictCls}" style="margin-top:8px;${verdictCol}"${_uxVerifyDetail(verify) ? ` title="${esc(_uxVerifyDetail(verify))}"` : ""}>${esc(_uxVerifySentence(verify, t))}</div>` +
        `<div style="margin-top:6px;display:flex;flex-direction:column;gap:2px;font-size:12px">${rows.join("")}</div>` +
        `<div class="card-caveat" style="margin-top:6px;font-size:11px">${esc(t("Every export writes a new dated folder and every volume in it: nothing is reused from an earlier backup, so this folder's bytes were all written by this one pass."))}</div>` +
        (facts.summary_path
          ? `<div class="muted" style="margin-top:4px;font-size:11px;overflow-wrap:anywhere">${esc(t("A summary of these facts was written beside the backup:"))} <code dir="ltr">${esc(facts.summary_path)}</code></div>`
          : (facts.summary_error
            ? `<div style="color:var(--err);margin-top:4px;font-size:11px;overflow-wrap:anywhere">${esc(t("The backup is written, but its summary file could not be:"))} ${esc(facts.summary_error)}</div>`
            : "")) +
        // Row 1331: build folders of earlier exports that the app left alone, each named.
        ((facts.leftover_build_folders || []).length
          ? `<div class="card-caveat" id="ux-export-left" style="margin-top:6px;overflow-wrap:anywhere">${esc(t("An earlier export left temporary files on this drive. The app could not delete them, or could not tell whether another computer is still using them. They may hold unencrypted files, your signing key and annotations among them. If no export is running, delete these folders yourself:"))}${facts.leftover_build_folders.map((p) => ` <code dir="ltr">${esc(p)}</code>`).join("")}</div>`
          : "");
      // A listener, not an inline handler: the button is re-drawn on every repaint.
      const again = host.querySelector ? host.querySelector("[data-ux-complete]") : null;
      if (again) again.addEventListener("click", () => _uxCompleteExport(again));
      const dismiss = host.querySelector ? host.querySelector("[data-ux-dismiss]") : null;
      if (dismiss) dismiss.addEventListener("click", () => _uxDismissExport(dismiss));
    }

    // The verify verdict as ONE sentence. The five not-verified cases stay apart: "off",
    // "cancelled", "could not be re-read", "no result recorded" and "FAILED" are
    // different facts, and a single missing "verified" would flatten the last one into
    // the others. A sixth, "not known here", is not a not-verified case at all.
    //
    // EVERY branch is a CLIENT-side keyed template, never the backend's own `reason`
    // string. The job writes those in English, and this is a caveat surface, which ships
    // x12 by the informed-consent non-negotiable — piping a backend sentence here would
    // render English under an Arabic heading. The backend's raw wording is still
    // available, as the technical DETAIL on the hover (_uxVerifyDetail), which is the
    // layering the convention asks for rather than a discarded fact.
    function _uxVerifySentence(verify, t) {
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const bad = Array.isArray(verify.bad) ? verify.bad.map(String) : [];  // row 461: a non-array reads as empty
      if (verify.state === "verified") return tf("Verified — all {total} volumes were re-read and matched their checksums.", { total: verify.total });
      // Row 1031 (R1025): a match read through the system's own cache is not a "Verified".
      if (verify.state === "reread") return tf("Written and re-read — all {total} volumes matched their checksums, but this system could not read past its own cache, so a drive that stored different bytes may not show here. Parity and the checksums a restore reads still check it.", { total: verify.total });
      if (verify.state === "failed") return tf("NOT verified — {n} of {total} volumes no longer match their checksum: {names}. Treat this backup as unreliable until it is written again.", { n: bad.length, total: verify.total, names: bad.join(", ") });
      if (verify.state === "off") return t("Not verified — verify-after-write was turned off for this export.");
      if (verify.state === "stopped") return t("Not verified — the re-read was cancelled. The volumes were written, but they were not read back.");
      if (verify.state === "unavailable") return t("Not verified — the volume set could not be read back off the destination.");
      // The folder holds a volume set whose export this app no longer remembers (it ran
      // another job or restarted since). Not a "Not verified": nobody has found anything
      // wrong, and "no corpus" -- what this used to render as -- was simply false (J1).
      if (verify.state === "not_held") return t("Verify result not known here — the app no longer holds what this export measured (it has run another job or restarted since). The volume figures below are read off the drive.");
      return t("Not verified — this export recorded no verify result.");
    }

    //: The backend's own English `reason`/`method` wording, for the hover. Kept BESIDE
    //: the translated sentence rather than instead of it: it names the exact mechanism
    //: (which volumes, compared against what) and is the thing an operator quotes when
    //: something is wrong.
    function _uxVerifyDetail(verify) {
      return [verify.reason, verify.method].filter(Boolean).join(" · ");
    }

    async function _uxLoadInventory() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const st = document.getElementById("ux-inv-status");
      const box = document.getElementById("ux-checklist");
      ooLive(st, () => t("Loading what's available…"));
      try {
        const inv = await api("/api/backup/inventory");
        _uxPaintInventory(inv, t, false);
        box.addEventListener("change", _uxSyncInside);
        ooLive(st, () => t("What do you want to back up?"));
      } catch (e) {
        ooLive(st, () => t("Could not load the inventory — see console"));
        console.error("ux inventory", e);
      }
    }

    //: The inventory the checklist was last drawn from, so a language switch can redraw
    //: its counts (R10) -- they are t()-rendered text the DOM walker cannot re-translate.
    let _uxInv = null;
    // Draws the checklist from one inventory read. A REDRAW (keep) keeps every tick the
    // operator already changed: the boxes are read before and written back after. A
    // fresh load starts from the defaults, as it always has.
    function _uxPaintInventory(inv, t, keep) {
      const box = document.getElementById("ux-checklist");
      if (!box || !inv) return;
      _uxInv = inv;
      const plain = document.getElementById("ux-export-plain");
      if (plain) plain.hidden = inv.library_encrypted !== false;
      const kept = {};
      for (const el of (keep ? Array.from(box.querySelectorAll("input[type=checkbox]")) : [])) {
        if (el.id) kept[el.id] = el.checked;
      }
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      // ONE keyed frame per count, chosen by number, the number through fmtNum (R10).
      const files = (n) => (n === 1 ? tf("{n} file", { n: fmtNum(n, 0) }) : tf("{n} files", { n: fmtNum(n, 0) }));
      {
        const c = inv.corpus || {}, b = c.breakdown || {};
        // An older server sent only the row total; it is shown as before rather than as 0.
        const srcN = (typeof b.sources_counted === "number") ? b.sources_counted : (b.sources || 0);
        // "Everything" is the default: a present category (count > 0) is CHECKED so a
        // backup includes the whole corpus + wiki + maps + models unless the user
        // unticks one (field ask 2026-07-02). Absent categories are disabled.
        // Q219 = a: the size an export would ACTUALLY write for this member, shown
        // BEFORE the export starts. `d.bytes` is the sum over the member's categories,
        // so a tick that carries two stores shows both; the per-store split rides the
        // hover (the layered-disclosure convention, invariant #17) rather than crowding
        // the row.
        const opt = (id, label, d) => {
          const parts = Object.entries(d.breakdown || {}).filter(([, x]) => (x.count || 0) > 0);
          // A member the export cannot yet WRITE is never offered, whatever it holds.
          // It would otherwise render CHECKED the moment it had content, carry no
          // categories, and write nothing -- a tick that lies about what the backup
          // contains, which is the one thing a backup dialog may never do. The reason
          // travels as the hover (invariant #17's layered disclosure) because a
          // disabled row with no explanation reads as a bug rather than as a boundary.
          const offerable = d.exportable !== false;
          const why = offerable ? "" : t(d.not_exportable_reason || "");
          // R729: a member that rides INSIDE the corpus artifact (the living-source stores)
          // says so on hover, beside the per-store split.
          const split = parts.length > 1
            ? parts.map(([k, x]) => ooLabelText(k, `${files(x.count || 0)} · ${humanBytes(x.bytes || 0)}`)).join(" · ")
            : "";
          const title = why || [d.note ? t(d.note) : "", split].filter(Boolean).join(" · ");
          const can = (offerable && (d.count || 0) > 0) || (offerable && (d.links_left_out || 0) > 0);  // row 1742: a backup names the models it leaves out
          const state = can ? "checked" : "disabled";
          const needs = d.needs_corpus ? ` data-needs-corpus="1" data-can="${can ? "1" : ""}"` : "";
          // R746: a store the backup does not carry yet is said in plain, VISIBLE words under
          // its row (never only in a hover), with why that costs little.
          const waitingNote = d.waiting_note ? `<div class="muted" data-waiting-note="1" style="font-size:12px;margin:0 0 4px 28px">${esc(t(d.waiting_note))}</div>` : "";
          // Ollama models that are here and that the tick does not carry: said in words, never by a smaller count alone.
          const lo = d.left_out || {models: 0};
          const leftNote = [lo.models === null ? t("Whether this backup leaves out some of your Ollama models could not be checked.")
              : lo.models ? tf("Ollama models this backup leaves out: {n}. They are in another model folder, their entry could not be read, or some of their files are missing.", {n: fmtNum(lo.models, 0)}) : "",
            lo.protected ? t("Ollama may also keep models in a folder this app is not allowed to read. This backup leaves out any that are there.") : "",
            (d.links_left_out || 0) > 0 ? t("Model files that lie outside the models folder behind a link, or cannot be found or opened, are not copied. To back them up, move the models folder as a whole, link it as a whole, or set it with OLLAMA_MODELS or HF_HUB_CACHE.") : ""]
            .filter(Boolean).map((s) => `<div class="card-caveat" data-left-out="1" style="margin:0 0 4px 28px">${esc(s)}</div>`).join("");
          return `<label class="switch" style="margin:0"${title ? ` title="${esc(title)}"` : ""}><input type="checkbox" id="ux-c-${id}" data-cats="${esc((Array.isArray(d.categories) ? d.categories : []).join(","))}"${needs} ${state}> ${esc(label)} <span class="muted">${esc(tf("({text})", { text: `${files(d.count || 0)} · ${humanBytes(d.bytes || 0)}` }))}</span></label>${waitingNote}${leftNote}`;
        };
        // ONE ordered list from the server drives the rows AND the categories each one
        // exports (`data-cats`), so a lane that lands later becomes a row with a real
        // size by appending one entry to src/backup/inventory.py -- with no second
        // mapping here to forget to keep in step. The legacy per-key fallback stays for
        // a server that predates the list.
        const members = inv.members || [
          { key: "models", label: "LLM models", categories: ["models", "hf_models"], ...(inv.models || {}) },
          { key: "maps", label: "Offline maps", categories: ["osm_regions"], ...(inv.maps || {}) },
          { key: "wiki", label: "Wikipedia dumps", categories: ["wiki_dumps"], ...(inv.wiki || {}) },
        ];
        // The corpus is CHECKED by default (a backup still means everything unless the
        // user says otherwise) but no longer `disabled`: it was un-untickable, so the
        // only way to copy models/maps/dumps was to re-encrypt and re-write the whole
        // corpus alongside them (field ask 2026-08-10: "backups should not force user to
        // backup articles and allow them to make compartmented backups"). The import side
        // already discovers corpus, large-data and newsletters independently and only
        // asks for a passphrase when the corpus is among them, so a corpus-less export
        // restores exactly as it is written.
        box.innerHTML =
          `<label class="switch" style="margin:0"><input type="checkbox" id="ux-c-corpus" checked> ${esc(t("Corpus"))} <span class="muted"${b.candidates_not_checked > 0 ? ` title="${esc(t("A candidate is a site the app found or was given but has not checked yet. It is not collected from and is not counted as a source."))}"` : ""}>${esc(tf("({text})", { text: [
            b.articles === 1 ? tf("{n} article", { n: fmtNum(1, 0) }) : tf("{n} articles", { n: fmtNum(b.articles || 0, 0) }),
            // Row 479 (R773): the sources figure counts only what the app collected from or may collect from now;
            // candidates not yet checked and the refused or switched-off rows are named apart (all are in the backup).
            srcN === 1 ? tf("{n} source", { n: fmtNum(1, 0) }) : tf("{n} sources", { n: fmtNum(srcN, 0) }),
            ...(b.candidates_not_checked > 0 ? [ooLabelText(t("candidates not yet checked"), fmtNum(b.candidates_not_checked, 0))] : []),
            ...(b.sources_other > 0 ? [ooLabelText(t("refused or switched off, never collected from"), fmtNum(b.sources_other, 0))] : []),
            b.dates === 1 ? tf("{n} date", { n: fmtNum(1, 0) }) : tf("{n} dates", { n: fmtNum(b.dates || 0, 0) }),
            b.keywords === 1 ? tf("{n} keyword", { n: fmtNum(1, 0) }) : tf("{n} keywords", { n: fmtNum(b.keywords || 0, 0) }),
            humanBytes(c.bytes || 0),
          ].join(" · ") }))}</span></label>` +
          members.map((m) => opt(m.key, t(m.label), m)).join("") +
          // S6.2: the same three categories, one artifact instead of two things. Not a
          // better option -- a different trade, so it is a choice and the hover says what
          // it costs. Disabled without a corpus because there would be no artifact to
          // carry them in, and an ignored tickbox is worse than a disabled one.
          `<label class="switch" style="margin:0" title="${esc(t("Inside the artifact they are encrypted and repairable like the corpus, so a restore needs one thing; copied alongside they stay readable on their own and cost nothing to write."))}"><input type="checkbox" id="ux-c-inside"> ${esc(t("Carry them inside the encrypted backup"))}</label>`;
      }
      for (const [id, on] of Object.entries(kept)) {
        const el = document.getElementById(id);
        if (el && !el.disabled) el.checked = on;
      }
      _uxSyncInside();
    }

    //: Every rendered opt-in member row (the corpus is not one -- it is always offered
    //: and has its own box). Carries `data-cats` = the folder-backup categories the
    //: member exports, which is the ONE mapping both the "inside" logic and the run read.
    function _uxMemberBoxes() {
      const box = document.getElementById("ux-checklist");
      if (!box) return [];
      return Array.from(box.querySelectorAll("input[type=checkbox][data-cats]"));
    }

    // The "inside" choice only means something when there IS an artifact and there ARE
    // files to put in it. Rather than silently ignoring the box in the other cases, it is
    // disabled and unticked, so what the run will do is what the dialog shows.
    function _uxSyncInside() {
      const inside = document.getElementById("ux-c-inside");
      if (!inside) return;
      const corpus = document.getElementById("ux-c-corpus");
      const withCorpus = !corpus || corpus.checked;
      // R729: a member that rides inside the corpus artifact (Living sources) can only be
      // ticked with the corpus; it is never a large-data file, so it does not count below.
      for (const el of _uxMemberBoxes()) {
        if (!el.dataset.needsCorpus) continue;
        const was = el.disabled;
        el.disabled = !(el.dataset.can && withCorpus);
        if (el.disabled) el.checked = false;
        else if (was) el.checked = true;
      }
      // Read the rendered member rows rather than a hardcoded key list, so a lane added
      // to the server's member list is counted here without a second edit.
      const any = _uxMemberBoxes().some((el) => el.checked && el.dataset.cats);
      const usable = withCorpus && any;
      inside.disabled = !usable;
      if (!usable) inside.checked = false;
    }

    function _uxEta(secs, t, approx) {
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      if (secs == null) return "";
      const m = Math.round(secs / 60);
      const txt = m >= 1 ? TF("{n} min", {n: m}) : TF("{n} s", {n: Math.max(1, Math.round(secs))});
      // "~" (and the word "estimate") signals a rule-of-three guess, not a promise —
      // the maintainer's ask: humans prefer an approximate number to none at all.
      return ` · ${approx ? "~" : ""}${TF("{d} left", {d: txt})}`;
    }
    // A rule-of-three time-remaining estimate from wall-clock elapsed and the fraction
    // done: remaining ≈ elapsed × (1 − frac) / frac. Deliberately simple + honest — it
    // assumes a steady rate and says so ("~ … left"). Held back until enough has run
    // (a few seconds AND ≥3% done) so the first wild guess never shows.
    function _uxRuleOfThree(startMs, frac) {
      if (frac == null || frac <= 0.03 || frac >= 1) return null;
      const elapsed = (Date.now() - startMs) / 1000;
      if (elapsed < 3) return null;
      return elapsed * (1 - frac) / frac;
    }
    // Honest progress view for a manager status. Managers that report a TOTAL
    // (folder bytes, newsletter files) give a real %; the volume engine streams and
    // knows no total ahead of time, so we show an INDETERMINATE bar + the phase + how
    // many volumes are done — never a fabricated/animated-fake percentage.
    function _uxVolPhase(phase, mode, t) {
      // `verifying` is the verify-after-write re-read (Q218), the pass that can double an
      // export's time on a slow drive. Without its own entry it fell through to the
      // "Backing up…" default and was never named on screen (J6).
      const back = { starting: t("Preparing…"), snapshot: t("Making a temporary copy of your data…"),
        building: t("Building encrypted volumes…"),
        volumes: t("Writing encrypted volumes…"), parity: t("Writing parity…"),
        verifying: t("Verifying volumes…"), done: t("Done.") };
      const rest = { verifying: t("Verifying volumes…"), reassembling: t("Reassembling the archive…"),
        merging: t("Merging (additive)…"), reindexing: t("Re-indexing merged articles…"), done: t("Done."),
        // "Progress everywhere" (§4 item 2): named labels for the run_restore
        // stages that are slow/significant enough to be worth naming distinctly
        // (a real corpus-file copy, the post-merge verification scan, the
        // atomic commit itself) -- every OTHER stage (the cheap post-commit
        // housekeeping: corpus_delta_*/corpus_epoch_bump/event_mirror_refresh/
        // quarantine_scan/work_induced_tally/prune_snapshots/prepare_staged)
        // honestly falls through to the generic "Restoring…" default below,
        // since they are typically sub-second and a distinct label per one
        // would be noise, not signal.
        verify: t("Verifying the merge…"),
        snapshot_working_copy: t("Snapshotting your corpus…"),
        pre_restore_snapshot: t("Snapshotting your corpus…"),
        swap: t("Committing…"),
        // The import run's OWN tail phase (ImportQueueManager._tune_after_run), not
        // one of run_restore's stages: an FTS5 'optimize' that runs once after the
        // last item. It is single-threaded and index-scaled, so on a large corpus it
        // is minutes of 100%-of-one-core work AFTER every item already reads "Done".
        tuning: t("Merging the search index…"),
        // R827 R7(a): the run's whole-file check of the live corpus, owed when a checkpoint was checked only on
        // the tables it wrote (ImportQueueManager._check_owed_corpus). Read-only; a Stop waits for it.
        checking_corpus: t("Checking the whole corpus file…") };
      // verify + restore share the phase names (verifying/reassembling); only a backup
      // uses the write-side names. Default is mode-aware so a verify never falls back to
      // "Backing up…" or shows a raw untranslated phase.
      const m = (mode === "backup" ? back : rest);
      const dflt = mode === "backup" ? t("Backing up…")
        : mode === "verify" ? t("Verifying volumes…") : t("Restoring…");
      return m[phase] || dflt;
    }
    // "phase 9 of 18" — the honest position of the current phase within THIS run.
    // Both numbers come from the backend (src/backup/merge.py::restore_stage_plan +
    // volume_job's own manager phases), never from a hardcoded denominator: a dry run
    // walks 5 stages, a committing restore 16, and one fewer when the re-index is
    // skipped. index 0 means the backend could not place the stage in its own plan —
    // an honest unknown, so we render nothing rather than a guess.
    function _uxPhaseCount(p, t) {
      const i = p.phase_index || 0, n = p.phase_total || 0;
      if (!i || !n || i > n) return "";
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      return ` · ${tf("phase {n} of {total}", { n: i, total: n })}`;
    }
    function _uxProgressView(kind, s, t) {
      if (kind === "export") {
        // R701: the export job carries its running phase's own counts; drawn as that phase is.
        const sub = { mode: "backup", state: s.state, progress: s.progress || {} };
        return _uxProgressView(s.phase === "folder" ? "folder" : "volumes", sub, t);
      }
      const p = s.progress || {};
      // Every count here is ONE keyed frame chosen by number, its figures through fmtNum
      // (R14): "12/40 files" and "3 restored, 0 skipped" welded raw numbers to English
      // nouns and adjectives that agree with nothing in most of the twelve locales.
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      if (kind === "newsletters") {
        const total = s.files_total || 0, done = s.files_done || 0;
        const pct = total ? (s.percent != null ? s.percent : Math.round(100 * done / total)) : null;
        // Each call passes its slots as a literal, which is what the slot check reads.
        const cnt = total === 1
          ? tf("{done} of {total} file", { done: fmtNum(done, 0), total: fmtNum(1, 0) })
          : tf("{done} of {total} files", { done: fmtNum(done, 0), total: total ? fmtNum(total, 0) : "?" });
        return { pct, indeterminate: !total, text: `${esc(cnt)}${esc(_uxEta(s.eta_seconds, t, true))}` };
      }
      if (kind === "folder") {
        const bt = p.bytes_total || 0, bc = p.bytes_copied || 0;
        const pct = bt ? Math.round(100 * bc / bt) : null;
        const n = s.mode === "restore" ? (p.restored || 0) : (p.copied || 0);
        const k = p.skipped || 0;
        const done = s.mode === "restore"
          ? (n === 1 ? tf("{n} file restored", { n: fmtNum(n, 0) }) : tf("{n} files restored", { n: fmtNum(n, 0) }))
          : (n === 1 ? tf("{n} file copied", { n: fmtNum(n, 0) }) : tf("{n} files copied", { n: fmtNum(n, 0) }));
        const skipped = k === 1 ? tf("{n} file skipped", { n: fmtNum(k, 0) }) : tf("{n} files skipped", { n: fmtNum(k, 0) });
        // frac drives the client-side rule-of-three ETA in _uxPoll (bytes are the honest
        // size measure for wiki/maps/models — the big, slow copies the user waits on).
        return { pct, indeterminate: !bt, frac: bt ? bc / bt : null,
          text: `${esc(done)}, ${esc(skipped)}` };
      }
      // volumes: mostly phase-driven + indeterminate, EXCEPT the merge/reindex phases,
      // which report real N-of-M progress — show a real bar there + drive the
      // rule-of-three ETA (field ask). The reindex phase used to be entirely silent
      // (frozen on the merge's last-reported step) for however long the post-merge
      // per-article re-index took — sometimes hours on a large restore, reading as a
      // hang (2026-07-19 field report).
      const phaseCount = esc(_uxPhaseCount(p, t));
      if (p.merge_steps) {
        const frac = Math.min(1, (p.merge_step || 0) / p.merge_steps);
        const label = p.merge_label
          ? `${esc(_uxVolPhase("merging", s.mode, t))} <span class="muted">${esc(tf("({text})", { text: `${fmtNum(p.merge_step || 0, 0)}/${fmtNum(p.merge_steps, 0)} · ${p.merge_label}` }))}</span>`
          : esc(_uxVolPhase("merging", s.mode, t));
        // phaseKey scopes the rule-of-three ETA to THIS phase (see _uxPoll): the
        // merge and the re-index are different units of work at wildly different
        // rates, so one baseline across both produced the field report's absurd
        // "4000 min left" the instant the phase flipped and frac reset to ~0.
        return { pct: Math.round(frac * 100), indeterminate: false, frac, phaseKey: "merge",
          text: label + `<span class="muted">${phaseCount}</span>` };
      }
      if (p.reindex_total) {
        const frac = Math.min(1, (p.reindex_done || 0) / p.reindex_total);
        const rx = p.reindex_total === 1
          ? tf("{done} of {total} article", { done: fmtNum(p.reindex_done || 0, 0), total: fmtNum(p.reindex_total, 0) })
          : tf("{done} of {total} articles", { done: fmtNum(p.reindex_done || 0, 0), total: fmtNum(p.reindex_total, 0) });
        // The brackets are the keyed frame (J-3), so zh and ja get their full-width pair.
        const label = `${esc(_uxVolPhase("reindexing", s.mode, t))} <span class="muted">${esc(tf("({text})", { text: rx }))}</span>`;
        return { pct: Math.round(frac * 100), indeterminate: false, frac, phaseKey: "reindex",
          text: label + `<span class="muted">${phaseCount}</span>` };
      }
      let extra = "";
      if (p.volumes_written) {
        extra += ` · ${esc(p.volumes_written === 1 ? tf("{n} volume", { n: fmtNum(1, 0) }) : tf("{n} volumes", { n: fmtNum(p.volumes_written, 0) }))}`;
      }
      if (p.bytes_written) extra += ` · ${esc(humanBytes(p.bytes_written))}`;
      // The re-read's own count, in the merge label's N/M shape. Only once the total is
      // known: the first report (sent before any volume is hashed) carries none, and a
      // "0/?" would be a figure made up for the gap.
      if (p.phase === "verifying" && p.volumes_total) {
        extra += ` · ${esc(p.volumes_total === 1
          ? tf("{done} of {total} volume", { done: fmtNum(p.volumes_verified || 0, 0), total: fmtNum(p.volumes_total, 0) })
          : tf("{done} of {total} volumes", { done: fmtNum(p.volumes_verified || 0, 0), total: fmtNum(p.volumes_total, 0) }))}`;
      }
      return { pct: null, indeterminate: true, phaseKey: `phase:${p.phase || ""}`,
        text: `${esc(_uxVolPhase(p.phase, s.mode, t))}${extra}<span class="muted">${phaseCount}</span>` };
    }
    function _uxPaintBar(bar, view) {
      if (!bar) return;
      bar.style.display = "";
      if (view.indeterminate || view.pct == null) bar.removeAttribute("value");
      else { bar.max = 100; bar.value = view.pct; }
    }
    // Poll a job's status endpoint, painting an honest <progress> bar + phase label.
    // Resolves with the final status object (so the caller can read its summary/tally).
    function _uxPoll(url, kind, ui) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      // "Corpus: Preparing…". The separator is the LOCALE's -- French puts a space before
      // the colon, Chinese and Japanese use a full-width one -- so it comes from a keyed
      // frame rather than a hardcoded ": " (J9). The frame is filled with two markers and
      // escaped first, then the markers are swapped for the prefix (text, escaped here)
      // and the progress (already HTML), so neither is escaped twice or not at all.
      // R701: the export job's prefix follows its phase (ui.prefixOf), read on every tick.
      let prefix = ui.prefix;
      const withPrefix = (html, pfx = prefix) => (!pfx ? html
        : esc(tf("{prefix}: {text}", { prefix: "\u0001", text: "\u0002" }))
          .replace("\u0001", () => esc(pfx)).replace("\u0002", () => html));
      // PER-PHASE ETA baseline (field report 2026-07-29: a 50,000-article import
      // quoted "~4000 min left"). This used to be ONE startMs for the whole job while
      // `view.frac` resets to ~0 at every phase boundary, so the rule of three computed
      // (verify + reassemble + merge + reindex-so-far) x (1-f)/f — charging the whole
      // preceding job to the fraction of the phase that had just started, an
      // over-estimate of roughly 5-15x early in the re-index. Re-baselining per phase
      // makes the estimate mean what it says: time left in THIS phase.
      let etaKey = null;
      let etaStart = Date.now();
      return new Promise((resolve, reject) => {
        // JOB-STATE-AS-TRUTH (field-test Item 9): a dropped/failed status poll does NOT
        // mean the backup failed — the job keeps running server-side. So a transport hiccup
        // shows an honest "connection hiccup — retrying" and keeps polling with backoff;
        // ONLY a backend-reported error/cancelled STATE is a real failure. Without this a
        // single lost /volumes/status poll printed a fatal "Backup failed: NetworkError"
        // over a healthy multi-hour job.
        let fails = 0;                    // consecutive poll-transport failures
        let lastGood = null;              // the last status a poll returned (row 366: the hiccup line's prefix)
        const MAX_FAILS = 40;             // give up POLLING (not the job) after ~minutes of backoff
        const tick = async () => {
          // R701: a watcher that is no longer THE one (a newer watcher took over, or the
          // dialog closed) stops here, without drawing: two pollers on one dialog painted
          // over each other and finished the same export twice.
          if (ui.alive && !ui.alive()) return resolve({ state: "detached" });
          let s;
          try {
            s = await api(url);
            fails = 0;                    // a good poll clears the hiccup
          } catch (e) {
            fails++;
            if (fails > MAX_FAILS) {
              return reject(new Error(t("Lost contact with the backup job — check the task manager; it may still be running.")));
            }
            // Row 366: drawn again in the language the operator switches to; the prefix is worked out again from the
            // last good status too, since `prefix` holds it already translated.
            const last = lastGood, pinned = prefix;
            ooLiveHtml(ui.label, () => withPrefix(`<span class="muted">${esc(t("Connection hiccup — retrying…"))}</span>`,
              ui.prefixOf && last ? ui.prefixOf(last) : pinned));
            setTimeout(tick, Math.min(1200 * Math.pow(1.6, fails - 1), 15000));
            return;
          }
          if (ui.alive && !ui.alive()) return resolve({ state: "detached" });
          const state = s.state || "";
          if (ui.onTick) ui.onTick(s);
          if (ui.prefixOf) prefix = ui.prefixOf(s);
          lastGood = s;
          const view = _uxProgressView(kind, s, t);
          _uxPaintBar(ui.bar, view);
          // A client-side rule-of-three ETA for byte/fraction-based jobs (folder copy);
          // the newsletter job carries its own backend eta_seconds already in view.text.
          const key = view.phaseKey || kind;
          if (key !== etaKey) { etaKey = key; etaStart = Date.now(); }
          const etaSec = _uxRuleOfThree(etaStart, view.frac);
          // Row 366: the line is a render kept by ooLiveHtml: a language switch draws it again from this status, with no request.
          const pfx = ui.prefixOf ? () => ui.prefixOf(s) : (() => prefix);
          const pinned = prefix;
          ooLiveHtml(ui.label, () => withPrefix(_uxProgressView(kind, s, t).text
            + esc(etaSec != null ? _uxEta(etaSec, t, true) : ""), ui.prefixOf ? pfx() : pinned));
          if (state === "done" || state === "paused") return resolve(s);  // paused = stopped, not a hang
          if (state === "error" || state === "failed" || state === "cancelled") {
            // Surface the REAL backend error (the volume manifest/checksum message),
            // never a bare "cancelled" — field report: "Import failed — see console".
            // "failed" is the export job's (R701), with its named reason in s.error.
            const err = new Error(s.error || (kind === "export" && state === "cancelled" ? t("Cancelled.") : (view.text || state)));
            // R701: the export's error_phase rides beside its untouched error. NOT err.status, which
            // api() uses for an HTTP status NUMBER: a job that ended badly is not a refused request.
            err.jobStatus = s;
            return reject(err);
          }
          setTimeout(tick, 1200);
        };
        tick();
      });
    }

    // Which phase is live, so the Pause button can address the right job and a Resume
    // re-enters where it left off. The volume + folder jobs are RESUMABLE (their manifest /
    // dest dir IS the durable progress), so pause never risks the partial data.
    let _uxPhase = null;   // "volumes" | "folder" | null

    // JOB-STATE-AS-TRUTH for the START request too (skeptic MED-LOW): the start/resume/verify
    // POST returns AFTER the worker thread is spawned, so a transport hiccup that loses the
    // RESPONSE (the request reached the server, the job is running) must NOT print a fatal
    // "failed". On a start error we consult /status: if the job is actually live we fall
    // through to the poll; only a genuine reject (no job / idle, or /status also unreachable)
    // re-throws so a real 400/409 still surfaces.
    // Path equality tolerant of a trailing slash (the backend stores str(Path(dest)), the UI holds
    // the raw input) — used to prove a masked/live job belongs to THIS destination, not another drive.
    function _uxSamePath(a, b) {
      const norm = (p) => String(p == null ? "" : p).replace(/[\\/]+$/, "");
      return norm(a) === norm(b);
    }

    async function _uxStartThenPoll(startCall, statusUrl, kind, ui, expect) {
      try {
        await startCall();
      } catch (e) {
        // R701: an ANSWER is never a lost response. A refusal the server sent (a 409 while a
        // restore runs, a 400 for a missing passphrase) is the outcome, and is shown; only a
        // start whose response never arrived (no status at all) is checked against the job.
        if (kind === "export" && e && typeof e.status === "number") throw e;
        let st = null;
        try { st = await api(statusUrl); } catch (_) { throw e; }  // can't confirm → original error
        const s = (st && st.state) || "";
        // Only a LIVE job (running|paused) proves the start reached the server despite the
        // lost response. NOT "done": a just-started job cannot be instantly done, so a "done"
        // here is a STALE state from a prior run and must not mask a failed start as complete.
        if (!(s === "running" || s === "paused" || (kind === "export" && s === "stopping"))) throw e;
        // …and the live job must be OURS. All volume ops share one manager + one /status, so a
        // 409 from an UNRELATED job (a Verify, a restore, or a backup to a DIFFERENT drive) would
        // otherwise be adopted here and its "done" reported as our corpus backup (data-safety bug:
        // the corpus for THIS dest is never written). Re-throw when mode/dest don't match ours.
        if (expect && expect.mode && st.mode && st.mode !== expect.mode) throw e;
        if (expect && expect.dest && st.dest && !_uxSamePath(st.dest, expect.dest)) throw e;
        // R701: a fresh export's folder is allocated by the server, so only its PARENT is ours to compare.
        if (expect && expect.parent && st.parent && !_uxSamePath(st.parent, expect.parent)) throw e;
        // else: the job is live AND ours despite the lost start response → poll it
      }
      return _uxPoll(statusUrl, kind, ui);
    }

    async function _uxRun(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const parent = (document.getElementById("ux-dest").value || "").trim();
      if (!parent) { toast(t("Enter a destination folder first."), "err"); return; }
      const prog = document.getElementById("ux-progress");
      // Which folder-backup categories a ticked member carries comes from the member
      // itself (`data-cats`, written by the inventory), never from a list repeated here:
      // the "LLM models" tick has always exported BOTH model stores, and a mapping kept
      // in two places is how the size shown beside it came to count only one of them.
      const blobs = [];
      for (const el of _uxMemberBoxes()) {
        if (!el.checked) continue;
        for (const c of (el.dataset.cats || "").split(",")) { if (c) blobs.push(c); }
      }
      // A corpus-less export is now a first-class choice, so neither half is assumed:
      // refuse an empty selection outright rather than writing a destination folder that
      // looks like a backup and holds nothing.
      const cCorpus = document.getElementById("ux-c-corpus");
      const wantCorpus = !cCorpus || cCorpus.checked;
      if (!wantCorpus && !blobs.length) {
        toast(t("Choose at least one thing to back up."), "err"); return;
      }
      // The passphrase protects the CORPUS. The large-data files are public,
      // re-downloadable blobs copied as-is (which is what makes 100 GB feasible), so
      // demanding one for a models-only export would be asking for a secret that
      // protects nothing.
      // S6.2: carry them INSIDE the artifact instead of copying them alongside it. Only
      // when a corpus is being written, because the artifact is what carries them.
      const insideBox = document.getElementById("ux-c-inside");
      const inside = !!(insideBox && insideBox.checked && !insideBox.disabled && wantCorpus && blobs.length);
      const pass = document.getElementById("ux-pass").value || "";
      if (wantCorpus && !pass) {
        toast(t("Enter a passphrase for the encrypted corpus."), "err"); return;
      }
      // Q218 = a: default ON, and re-read from the box on every start -- including a
      // RESUME, which must re-supply every control it carries rather than leaning on a
      // default. A resumable job that only re-passes its cursor is where a data-safety
      // control silently flips.
      const vBox = document.getElementById("ux-verify");
      const verifyAfterWrite = !vBox || vBox.checked;
      // What THIS export carries, fixed at its start, so a folder copy resumed later
      // names the same parts rather than re-reading ticks the user may have changed (W1).
      _uxExportIncluded = { corpus: wantCorpus, blobs: blobs.slice() };
      btn.disabled = true;
      const sumHost = document.getElementById("ux-summary");
      if (sumHost) sumHost.innerHTML = "";
      // R701: ONE server-side export job. The server allocates the dated folder (R5;
      // Q210-Q213), records what was asked for in it (J-1), runs the corpus volumes, checks
      // they are a finished BACKUP of THIS folder (the data-safety gate of field 2026-07-14,
      // which used to run here and now runs in src/backup/export_job.py, unchanged), and
      // only then copies the large-data files into the same folder -- or skips the copy when
      // they ride INSIDE the artifact (S6.2). This page starts it and reads its one status,
      // so a reload between the phases no longer leaves the copy unstarted: the reopened
      // dialog re-attaches to the job. The passphrase goes to the job once; nothing echoes it.
      prog.innerHTML = `<span class="muted">${esc(t("Preparing the export folder…"))}</span>`;
      // R729: the living-source stores ride inside the corpus artifact, so only with it.
      const lanes = wantCorpus && _uxMemberBoxes().some((el) => el.dataset.needsCorpus && el.checked && !el.disabled);
      await _uxWatchExport(btn, () => api("/api/backup/export/start", { method: "POST", body: JSON.stringify({
        parent, corpus: wantCorpus, categories: blobs, inside, lanes, passphrase: pass, verify_after_write: verifyAfterWrite }) }),
        { mode: "backup", parent });
    }

    // Watch the ONE export job to its end (R701): a straight run, a resume and a re-attach
    // after a reload all end here. ``startCall`` (absent on a re-attach) is made
    // job-state-as-truth by _uxStartThenPoll: a lost start response with the job live and
    // ours is watched, never reported as a failure. The prefix follows the job's phase.
    //
    // ONE WATCHER AT A TIME. Each call takes the next generation; an older watcher whose
    // generation is no longer current -- or any watcher once the dialog is closed -- stops
    // polling and draws nothing more (_uxPoll's ui.alive). The dated folder is remembered
    // the moment the server names it -- the start's own answer, then every status tick --
    // not only at the end: a restart mid-export must still find it to offer «Resume export».
    let _uxWatchGen = 0;
    //: The export whose completion was drawn (its folder and start time), so it is drawn once.
    let _uxFinishedKey = null;
    async function _uxWatchExport(btn, startCall, expect) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const prog = document.getElementById("ux-progress");
      const bar = document.getElementById("ux-bar");
      const pauseBtn = document.getElementById("ux-pause");
      const cancelBtn = document.getElementById("ux-cancel");
      const dlg = document.getElementById("ux-export");
      const gen = ++_uxWatchGen;
      const alive = () => gen === _uxWatchGen && (!dlg || !!dlg.open);
      const remember = (st) => {
        if (st && st.dest) { _uxExportDir = st.dest; _uxRememberExportDir(st.dest); }
      };
      if (btn) btn.disabled = true;
      if (pauseBtn) { pauseBtn.style.display = ""; pauseBtn.disabled = false; pauseBtn.dataset.mode = "pause"; pauseBtn.textContent = t("Pause"); }
      if (cancelBtn) { cancelBtn.style.display = ""; cancelBtn.disabled = false; }
      const ui = { bar, label: prog, alive, onTick: remember,
        prefixOf: (st) => (st.phase === "folder" ? t("Large data") : t("Corpus")) };
      const hide = () => {
        if (bar) bar.style.display = "none";
        if (pauseBtn) pauseBtn.style.display = "none";
        if (cancelBtn) cancelBtn.style.display = "none";
      };
      const start = startCall ? async () => { const r = await startCall(); remember(r); return r; } : null;
      try {
        const s = start
          ? await _uxStartThenPoll(start, "/api/backup/export/status", "export", ui, expect)
          : await _uxPoll("/api/backup/export/status", "export", ui);
        if (!alive() || (s && s.state === "detached")) return;  // superseded or closed: the newer watcher draws
        remember(s);
        if (s && s.requested) _uxExportIncluded = { corpus: !!s.requested.corpus, blobs: (s.requested.categories || []).slice() };
        if (s && s.state === "paused") {
          _uxPhase = s.phase || null;
          _uxShowPaused(prog, bar, pauseBtn, t);
          if (btn) btn.disabled = false;
          return;
        }
        _uxPhase = null;
        hide();
        const key = `${(s && s.dest) || _uxExportDir}|${(s && s.started_at) || ""}`;
        if (_uxFinishedKey !== key) {
          _uxFinishedKey = key;
          await _uxFinishExport(prog, (s && s.dest) || _uxExportDir, t);
        }
      } catch (e) {
        if (!alive()) return;
        if (e && typeof e.status === "number" && start) {
          // The server REFUSED the start or the resume (it answered, with a reason): nothing
          // started and the export is as it was. A refused resume stays a paused export.
          hide();
          const said = ooServerText(e.message || e);
          if (expect && expect.dest) {
            _uxShowPaused(prog, bar, pauseBtn, t);
            prog.innerHTML += `<div style="color:var(--err)">${esc(t("Could not resume:"))} ${esc(said)}</div>`;
          } else {
            prog.innerHTML = `<span style="color:var(--err)">${esc(t("Could not start:"))} ${esc(said)}</span>`;
          }
          if (btn) btn.disabled = false;
          return;
        }
        _uxPhase = null;
        hide();
        // The dialog's own error colour, not the floating .note toast box (W6; B13's fix
        // for the import dialog): the toast class slid in with a shadow inside the panel.
        prog.innerHTML = `<span style="color:var(--err)">${esc(t("Backup failed:"))} ${esc(_uxExportErrorText(e && e.jobStatus, (e && e.message) || e))}</span>`;
        console.error("ux export", e);
      }
      if (btn) btn.disabled = false;
    }

    // The export's error in the operator's language (R701). The server sends a manager's
    // own sentence UNCHANGED and the phase it came from beside it (error_phase), so the
    // whole-message translations in ooServerText still match it -- the wrong-passphrase
    // sentence, the data-safety gate's refusal -- and the phase is the locale's own
    // "{prefix}: {text}" frame, never English welded to the front of the message.
    function _uxExportErrorText(st, fallback) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const text = ooServerText((st && st.error) || fallback || "");
      const ph = st && st.error_phase;
      if (ph !== "volumes" && ph !== "folder") return text;
      return tf("{prefix}: {text}", { prefix: ph === "folder" ? t("Large data") : t("Corpus"), text });
    }

    // THE ONE COMPLETION, for a straight run and a resumed large-data copy alike (W1). A
    // folder copy resumed after a pause used to end on a bare "Backup complete →" line:
    // no "Included:" line, no facts panel, and -- because the summary POST lived only in
    // _uxRun -- no BACKUP_SUMMARY.md written into the folder at all.
    let _uxExportIncluded = null;
    async function _uxFinishExport(prog, dest, t) {
      const sumHost = document.getElementById("ux-summary");
      // Name what is actually in it. Now that the corpus can be left out, "Backup
      // complete" alone would let a models-only export read months later as a full one
      // -- the reader has no other way to tell, and that is the expensive direction to
      // be wrong in.
      const inc = _uxExportIncluded || { corpus: false, blobs: [] };
      const included = [];
      if (inc.corpus) included.push(t("Corpus"));
      if (inc.blobs.includes("models")) included.push(t("LLM models"));
      if (inc.blobs.includes("osm_regions")) included.push(t("Offline maps"));
      if (inc.blobs.includes("wiki_dumps")) included.push(t("Wikipedia dumps"));
      prog.innerHTML = `<b>${esc(t("Backup complete →"))}</b> <span dir="ltr" style="overflow-wrap:anywhere">${esc(dest)}</span>`
        + (included.length ? `<div class="muted" style="font-size:12px;margin-top:2px">`
          + `${esc(t("Included:"))} ${esc(included.join(" · "))}</div>` : "");
      // BACKUP_SUMMARY.md is written LAST (Q209 = a), after both phases and after the
      // verify-after-write pass -- which is what lets it carry the verify verdict
      // rather than promise one. A failure HERE is not a failed backup: the bytes are
      // on the drive and verified, so it degrades to a named note beside a completion
      // line that stands, never to "Backup failed".
      try {
        const written = await api("/api/backup/export-summary", { method: "POST", body: JSON.stringify({ dir: dest }) });
        _uxRenderExportPanel({ ...(written.facts || {}), summary_path: written.summary_path }, t);
        // The folder, not this page, has the last word on whether it is complete (J-1).
        const miss = (written.facts && written.facts.missing) || {};
        if (miss.corpus || (miss.categories || []).length || ((written.facts && written.facts.left_out) || {}).count) {
          ooLiveHtml(prog, () => `<b>${esc(t("Backup incomplete →"))}</b> <span dir="ltr" style="overflow-wrap:anywhere">${esc(dest)}</span>`);
        }
      } catch (e) {
        if (sumHost) sumHost.innerHTML = `<div style="color:var(--err);margin-top:8px">${esc(t("The backup is written, but its summary file could not be:"))} ${esc(e.message || e)}</div>`;
        console.error("ux summary", e);
      }
    }

    // Finish an INCOMPLETE export (J-1), IN THAT SAME FOLDER, through the export job's
    // resume (R701): the server continues the phase the folder's request record names, or
    // -- for a record older than the job -- copies the large-data files the folder is
    // missing. What it carries comes from the panel's facts, i.e. from the request the
    // server recorded, never from the checklist, whose ticks may have changed.
    async function _uxCompleteExport(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const facts = _uxExportFacts || {};
      const dest = facts.destination;
      const req = facts.requested || {};
      const cats = ((facts.missing || {}).categories || []).slice();
      if (!dest) return;
      const body = { dir: dest };
      // The passphrase only where the server will run the corpus phase: the record names it,
      // or a record older than the cursor still lacks the corpus. A done or cancelled
      // export's resume is the large-data copy alone, and needs none.
      if (req.phase === "volumes" || (req.phase == null && (facts.missing || {}).corpus)) {
        const pass = (document.getElementById("ux-pass") || {}).value || "";
        if (!pass) { toast(t("Enter the passphrase to resume the corpus backup."), "err"); return; }
        const vBox = document.getElementById("ux-verify");
        body.passphrase = pass;
        body.verify_after_write = !vBox || vBox.checked;
      }
      if (btn) btn.disabled = true;
      _uxExportDir = dest;
      _uxPhase = body.passphrase ? "volumes" : "folder";  // what a refused resume's Resume button re-asks
      _uxExportIncluded = { corpus: !!(req.corpus || facts.corpus_included), blobs: (req.categories || cats).slice() };
      const sumHost = document.getElementById("ux-summary");
      if (sumHost) sumHost.innerHTML = "";
      await _uxWatchExport(document.getElementById("ux-run"),
        () => api("/api/backup/export/resume", { method: "POST", body: JSON.stringify(body) }), { mode: "backup", dest });
    }

    // Paused ≠ complete (the paused-state label, field-test Item 9): show the honest state
    // and flip the button to Resume so the user continues where it left off.
    function _uxShowPaused(prog, bar, pauseBtn, t) {
      if (bar) bar.style.display = "none";
      // Row 366: kept renders, drawn again in the language the operator switches to.
      ooLiveHtml(prog, () => `<b>${esc(t("Backup paused."))}</b> ${esc(t("Resume to continue where it left off."))}`);
      if (pauseBtn) { pauseBtn.style.display = ""; pauseBtn.disabled = false; pauseBtn.dataset.mode = "resume"; ooLive(pauseBtn, () => t("Resume")); }
      // R701: a paused export can be cancelled too (the server takes it), so the button stays.
      const cancelBtn = document.getElementById("ux-cancel");
      if (cancelBtn) { cancelBtn.style.display = ""; cancelBtn.disabled = false; }
    }

    // Pause the export's running phase, or resume a paused export -- in the SAME dated
    // folder, continuing from the volumes or files already written (R701).
    async function _uxPauseResume(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (btn.dataset.mode === "resume") { btn.dataset.mode = "pause"; await _uxResume(btn); return; }
      btn.disabled = true;
      try { await api("/api/backup/export/pause", { method: "POST" }); }
      catch (e) { toast(t("Could not pause:") + " " + (e.message || e), "err"); btn.disabled = false; }
      // The watch then observes state="paused" and _uxShowPaused flips this button to Resume.
    }

    async function _uxResume(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The server resumes the phase the export paused in, in its own folder; it never
      // allocates a second one. The corpus phase needs the passphrase again (the job let
      // go of it once that phase had started); the large-data copy needs none.
      const body = { dir: _uxExportDir || "" };
      if (_uxPhase === "volumes") {
        const pass = (document.getElementById("ux-pass") || {}).value || "";
        if (!pass) {
          btn.dataset.mode = "resume";
          toast(t("Enter the passphrase to resume the corpus backup."), "err");
          return;
        }
        // Q218 = a: re-supplied on a resume too, never left to a default.
        const vBox = document.getElementById("ux-verify");
        body.passphrase = pass;
        body.verify_after_write = !vBox || vBox.checked;
      }
      btn.dataset.mode = "pause"; ooLive(btn, () => t("Pause")); btn.disabled = false;
      await _uxWatchExport(document.getElementById("ux-run"),
        () => api("/api/backup/export/resume", { method: "POST", body: JSON.stringify(body) }),
        { mode: "backup", dest: _uxExportDir });
    }

    // Cancel an UNFINISHED export named by the panel (R701): paused, failed, or left by an
    // app restart. The server cancels it from its folder's record -- its partial volumes go,
    // the record says cancelled -- so «Resume export» stops being offered for it.
    async function _uxDismissExport(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const dest = (_uxExportFacts || {}).destination;
      if (!dest) return;
      if (!confirm(t("Cancel this export? Corpus volumes written so far are removed from the folder; large-data files already copied stay."))) return;
      if (btn) btn.disabled = true;
      try { await api("/api/backup/export/cancel", { method: "POST", body: JSON.stringify({ dir: dest }) }); }
      catch (e) { toast(t("Could not cancel:") + " " + ooServerText(e.message || e), "err"); if (btn) btn.disabled = false; return; }
      const host = document.getElementById("ux-summary");
      if (host) host.replaceChildren();
      _uxExportFacts = null;
      ooLiveHtml(document.getElementById("ux-progress"), () => `<span style="color:var(--err)">${esc(t("Backup failed:"))} ${esc(t("Cancelled."))}</span>`);
    }

    // Cancel the running export (R701). A cancelled corpus phase removes its partial volume
    // set -- never mistakable for a good backup -- so it asks first.
    async function _uxCancelExport(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Cancel this export? Corpus volumes written so far are removed from the folder; large-data files already copied stay."))) return;
      if (btn) btn.disabled = true;
      let r = null;
      try { r = await api("/api/backup/export/cancel", { method: "POST" }); }
      catch (e) { toast(t("Could not cancel:") + " " + ooServerText(e.message || e), "err"); if (btn) btn.disabled = false; return; }
      // A RUNNING export's watcher sees the cancel and draws it. A PAUSED one has no
      // watcher (its worker had ended), and the server cancelled it at once: draw it here.
      if (r && r.state === "cancelled") {
        _uxPhase = null;
        const bar = document.getElementById("ux-bar");
        const pauseBtn = document.getElementById("ux-pause");
        if (bar) bar.style.display = "none";
        if (pauseBtn) pauseBtn.style.display = "none";
        if (btn) btn.style.display = "none";
        ooLiveHtml(document.getElementById("ux-progress"), () => `<span style="color:var(--err)">${esc(t("Backup failed:"))} ${esc(t("Cancelled."))}</span>`);
        const run = document.getElementById("ux-run");
        if (run) run.disabled = false;
      }
    }

    // ---- Unified Import dialog (folder discovery) -------------------------- //
    // Point at a folder -> /api/backup/import-scan classifies it -> a checklist of what
    // was FOUND -> restore/import the selected kinds via the existing endpoints. Additive.
    let _uxImFound = null, _uxImSrc = "";

    function openUnifiedImport() {
      document.getElementById("ux-imp-checklist").innerHTML = "";
      document.getElementById("ux-imp-status").textContent = "";
      document.getElementById("ux-imp-progress").textContent = "";
      document.getElementById("ux-imp-summary").innerHTML = "";
      _uxImSummaryArgs = null;
      document.getElementById("ux-imp-last").innerHTML = "";
      const bar = document.getElementById("ux-imp-bar"); if (bar) bar.style.display = "none";
      document.getElementById("ux-imp-pass-row").style.display = "none";
      _uxImKeyRows([], [], (x) => x);  // a reopen is a fresh page: no other backup's passphrase fields linger
      for (const id of ["ux-imp-pass", "ux-imp-corpus-pass"]) { const el = document.getElementById(id); if (el) el.value = ""; }
      document.getElementById("ux-imp-run").disabled = true;
      // ...and the scan's OTHER two parts (2026-09-27 re-walk, I-5). Only a scan sets the
      // trust row, so it stayed up -- a trust statement and its caveat under an empty
      // checklist -- and the folder stayed in the field though `_uxImSrc` (the folder the
      // dialog considers scanned) is cleared just below. A reopen is a fresh page (R1):
      // the whole scan goes, not two thirds of it.
      _uxImTrustRow(false);
      document.getElementById("ux-imp-src").value = "";
      _uxImFound = null; _uxImSrc = "";
      // The re-index read is module-level and outlives the dialog, so a reopen used to
      // render the PREVIOUS run's snapshot -- a stage-4 figure and an "analytics are
      // complete" statement from minutes ago, shown as current, until the first tick
      // replaced them. Cleared here: unknown-until-read ("could not be read") is an
      // honest momentary answer; a stale number presented as current is not. The zeroed
      // timestamp makes the very next tick take the read rather than wait out its pacing.
      _uxImRx = null; _uxImRxAt = 0;
      // ...and the RUN's own surfaces too (R1). Nothing cleared them, so a finished run's
      // header, stage rows, statements and per-backup rows were still in the DOM from
      // the last time the dialog was open, whatever _uxImReattach then decided. Emptied
      // here with their signatures, so the reattach renders onto a genuinely blank page.
      _uxImResetRunView();
      _uxSafetyCopiesReset();
      document.getElementById("ux-import").showModal();
      // A FRESH PAGE (R1, Q201 = a). Reopening after an import used to re-render the
      // whole previous run here -- summary, per-item rows, corpus delta -- so the
      // dialog you came back to was the last import's report rather than a place to
      // start the next one. One quiet line now says a previous run exists and links
      // its persisted report, which is where the detail belongs.
      _uxImLastLine();
      _uxImCheckpointNote();
      // Reattach to a run already in flight on the SERVER (ruling item 16): a reload no
      // longer decapitates an import, so the dialog must be able to find it again.
      _uxImReattach();
    }

    // Q201 = a: "Last import - <when> - <n> articles - open report", and nothing else.
    // Reads the newest persisted report from /import-reports, which had no frontend
    // caller at all before this. Three honesty rules ride in one line: an absent
    // article figure renders NO number (a 0 there would say the import added nothing,
    // which is a different fact from "we could not read it"); a run that did not
    // complete is labelled, and its figure says PLANNED, because a plan is computed
    // before the commit point; and a failed read renders nothing rather than a
    // fabricated "no imports yet".
    async function _uxImLastLine() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const host = document.getElementById("ux-imp-last");
      if (!host) return;
      let reports = null, st = null;
      try {
        const [r, q] = await Promise.all([
          api("/api/backup/import-reports"),
          // Which run is in flight, if any (Y7). Unreadable is not fatal: the line then
          // reads as it always did, rather than going blank over a status we lack.
          api("/api/backup/import-queue/status").catch(() => null),
        ]);
        reports = (r && r.reports) || [];
        st = q;
      } catch (e) {
        host.innerHTML = "";  // could not read: say nothing, never "no imports yet"
        return;
      }
      reports = _uxImFinishedReports(reports, st);
      if (!reports.length) { host.innerHTML = ""; return; }
      host.innerHTML = _uxImLastLineHtml(_uxImRunSummary(reports), t, tf);
    }

    // THE LAST FINISHED IMPORT (2026-09-26 leftovers, Y7). A run of several backups
    // persists a report as each one commits, so while it was still going the line summed
    // the reports it had written SO FAR and called that "Last import" -- "2,400 articles"
    // for an import half-way to 4,800, a total no import ever had. Pure: while the queue
    // reports a run in flight, every report written since that run STARTED is its own
    // (one run at a time holds the import window) and is left out, so the line describes
    // the import before it. The time test rather than the run id, because a report is
    // stamped with its run only after it lands; between the two it would read as a
    // run of its own.
    function _uxImFinishedReports(reports, st) {
      if (!st || st.state !== "running" || st.started_at == null) return reports || [];
      const since = Number(st.started_at) * 1000;
      return (reports || []).filter((r) => {
        const at = Date.parse(r && r.created_at);
        return !(Number.isFinite(at) && at >= since);
      });
    }

    // THE LAST IMPORT, not the last REPORT (2026-09-26, I7). One run of several backups
    // leaves one report per backup, stamped with the run's id, so the line quoted
    // whichever backup finished last: "1,200 articles" for a 4,800-article import, and
    // "0 articles" for a run of cumulative backups whose last one added nothing new.
    // Pure: the newest report's run, summed. Each report counts only what ITS backup
    // added (measured against what the earlier ones had already merged), so the sum
    // never counts an article twice; and if any member's figure is absent or merely
    // PLANNED the total is unknown, and the line prints no number rather than a part.
    function _uxImRunSummary(reports) {
      const head = reports && reports[0];
      if (!head || !head.run_id) return head || null;
      const members = reports.filter((r) => r && r.run_id === head.run_id);
      if (members.length < 2) return head;
      // Row 1246: the run's left-out report names backups that added nothing and did not run. It is counted on the
      // line, never in the article total (it has no figure, and a 0 would be a count) or the outcome.
      const ran = members.filter((r) => r.kind !== "leftout");
      const leftOut = members.reduce((a, r) => a + (r.kind === "leftout" ? Number(r.left_out_total || 0) : 0), 0);
      // One backup ran: its own report is the run's figure, exactly as before a left-out report sat beside it.
      if (ran.length === 1) return { ...ran[0], left_out_total: leftOut };
      const whole = ran.length > 0 && ran.every((r) => r.articles != null && r.articles_basis === "merged");
      const failed = ran.find((r) => r.outcome && r.outcome !== "ok");
      // The line stands on the newest report that RAN (its link, kind and outcome), never on the left-out one, whatever
      // order the files' times put them in.
      const top = ran[0] || head;
      return {
        ...top,
        articles: whole ? ran.reduce((a, r) => a + Number(r.articles || 0), 0) : null,
        articles_basis: whole ? "merged" : top.articles_basis,
        outcome: failed ? failed.outcome : top.outcome,
        newly_followed: members.reduce((a, r) => a + Number(r.newly_followed || 0), 0),
        lanes_owed: members.reduce((a, r) => a + Number(r.lanes_owed || 0), 0),
        left_out_total: leftOut,
      };
    }

    // The line itself, as a PURE function of one report row: the only way to assert
    // what it says rather than that the identifiers appear in the source (the recorded
    // "a substring proves a field is MENTIONED, never that it reaches the output").
    function _uxImLastLineHtml(rep, t, tf) {
      if (!rep || !rep.filename) return "";
      const bits = [];
      bits.push(`<b>${esc(t("Last import"))}</b>`);
      if (rep.created_at) bits.push(esc(fmtDateTime(rep.created_at)));
      if (rep.articles != null) {
        const n = fmtNum(Number(rep.articles), 0);
        bits.push(rep.articles_basis === "planned"
          ? esc(tf("{n} articles planned", { n }))
          : esc(tf("{n} articles", { n })));
      }
      // R729: pages the backup's living sources made this computer follow. The import
      // fetched nothing; the hover says what decides whether anything ever is.
      if (Number(rep.newly_followed) > 0) {
        bits.push(`<span title="${esc(t("The import fetched nothing. These pages join the ordinary schedule, and airplane mode, consent and the lane's own switch still decide whether anything is fetched."))}">${esc(tf("{n} pages newly followed", { n: fmtNum(Number(rep.newly_followed), 0) }))}</span>`);
      }
      // R729: living sources this import did not merge yet (held behind the import queue,
      // or failed). Visible, with what to do in the hover, until a later import merges them.
      if (Number(rep.lanes_owed) > 0) {
        bits.push(`<span style="color:var(--caveat)" title="${esc(t("Import this backup again once the import queue has finished. Its living sources merge then; its articles are not imported twice."))}">${esc(t("Living sources not merged yet"))}</span>`);
      }
      // Row 1246: backups the import left out (wrong or unchecked passphrase), counted; the history names them.
      if (Number(rep.left_out_total) > 0) {
        bits.push(`<span style="color:var(--caveat)">${esc(ooLabelText(t("Left out"), fmtNum(Number(rep.left_out_total), 0)))}</span>`);
      }
      // Coloured text, never the toast `.note` box inside a sentence (Y2, as I9 did for
      // the run header): the box's padding and shadow broke the one quiet line apart.
      // A left-out report on its own is not a run that failed: its outcome word says what it records.
      if (rep.outcome && rep.outcome !== "ok" && rep.kind !== "leftout") {
        bits.push(`<span style="color:var(--err)">${esc(t("did not complete"))}</span>`);
      }
      const href = `/api/backup/import-reports/${encodeURIComponent(rep.filename)}?format=md`;
      bits.push(`<a href="${href}" target="_blank" rel="noopener">${esc(t("open report"))}</a>`);
      return bits.join(" \u00b7 ");
    }

    // Q216 = a: what the checkpoint costs, from the queue's OWN resolved K so the
    // sentence can never disagree with the number the run will use. Composed with tf()
    // from a keyed template rather than rendering the backend's `checkpoint.note`,
    // which is English prose (the recorded rule that a method/reason/caveat field is
    // documentation for a reader, so it is subject to i18n).
    async function _uxImCheckpointNote() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const host = document.getElementById("ux-imp-checkpoint");
      if (!host) return;
      let k = null;
      try {
        const st = await api("/api/backup/import-queue/status");
        k = st && st.checkpoint && st.checkpoint.k;
      } catch (e) { /* best-effort: a sentence we cannot ground is not printed */ }
      host.innerHTML = _uxImCheckpointHtml(k, t, tf);
    }

    function _uxImCheckpointHtml(k, t, tf) {
      const n = Number(k);
      if (!Number.isFinite(n) || n < 1) return "";  // unread K: no claim at all
      if (n === 1) return esc(t("Every backup is verified and written to your corpus as soon as it finishes."));
      return esc(tf(
        "Verified and written to your corpus once every {k} backups \u2014 nothing is durable until a save, so a stop or a crash before one means those backups have to be imported again.",
        { k: n }
      ));
    }

    // REMOVED 2026-09-16 (R1, Q201 = a): `_uxShowLastCompletedSummary`.
    //
    // It existed for a real field report (2026-07-16, "after a successful import the
    // interface doesn't show the amounts of deduplicated and other import statistics"):
    // a long restore outlives the browser tab, so the JS closure that would have
    // rendered the result is gone, and reopening the dialog used to blank the summary
    // and discard it forever. Its fix was to recover each job manager's last completed
    // summary and re-render the FULL report on every reopen.
    //
    // The maintainer's own ruling reverses that shape, not the need behind it: the
    // dialog is a fresh page (R1), and the result now lives in the PERSISTED import
    // report, which survives the tab, the process and the machine -- strictly more
    // durable than a process-wide singleton's last summary ever was. `_uxImLastLine`
    // is what points at it, and Settings -> Data & backup lists every one (Q222 = b).
    // Recorded here rather than deleted silently, because the next reader of the
    // 2026-07-16 report needs to know where its answer went.

    // VERIFY a backup at the source folder without restoring (field-test Item 9). Runs the
    // shipped /volumes/verify job: manifest signature + every volume + parity checksum; with
    // a passphrase every volume is additionally stream-decrypted into a hash sink (nothing
    // written, the live corpus untouched). Names exactly which volumes are bad and whether
    // parity can still recover them — honest, no score.
    async function _uxImVerify(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const src = (document.getElementById("ux-imp-src").value || "").trim();
      if (!src) { toast(t("Enter a folder to scan."), "err"); return; }
      const st = document.getElementById("ux-imp-status");
      const summary = document.getElementById("ux-imp-summary");
      const bar = document.getElementById("ux-imp-bar");
      const prog = document.getElementById("ux-imp-progress");
      // A passphrase is OPTIONAL for verify (structural check needs none); with it, the
      // deep decrypt-check runs. Reveal the field so the user can add one if they want it.
      document.getElementById("ux-imp-pass-row").style.display = "block";
      const passEl = document.getElementById("ux-imp-pass");
      const pass = (passEl && passEl.value) || "";
      // NOT DURING AN IMPORT (2026-09-26, I8). The volumes manager runs one job at a time
      // and the import's restore IS that job, so a verify cannot start -- and pointing the
      // one chain at it froze the run's rows. Said in plain words, before anything moves.
      if (_uxImWatch === "queue" || (_uxImLastStatus && _uxImLastStatus.state === "running")) {
        toast(t("An import is running — verify the backup once it has finished."), "err");
        return;
      }
      // Row 350: the summary now belongs to this verify, so the import half must not redraw its old summary over it on a
      // language switch (its oo:langchange listener runs before the verify panel's).
      summary.replaceChildren(); _uxImSummaryArgs = null; ooLive(st, () => t("Verifying…")); btn.disabled = true;
      try {
        // ONE chain (Q206 = a): the start is still guarded by the same
        // job-state-as-truth check _uxStartThenPoll applies -- a lost START response
        // must not print a fatal over a job that is genuinely running -- and the
        // POLLING then belongs to _uxImTick, which is the only thing in this dialog
        // that owns #ux-imp-bar. The guard accepts only a live VERIFY job (I8).
        await _uxImStartGuarded(
          () => api("/api/backup/v2/volumes/verify", { method: "POST", body: JSON.stringify({ src, passphrase: pass }) }),
          "/api/backup/v2/volumes/status", "verify");
        const s = await _uxImWatchVerify();
        if (bar) bar.style.display = "none"; prog.replaceChildren();
        _uxRenderVerify(summary, (s && s.summary && s.summary.report) || {}, t);
        st.replaceChildren();
      } catch (e) {
        if (bar) bar.style.display = "none"; prog.replaceChildren();
        ooLiveHtml(summary, () => `<span style="color:var(--err)">${esc(t("Verification failed:"))} ${esc(ooServerText(e.message || e))}</span>`);
        st.replaceChildren();
      }
      btn.disabled = false;
      // The chain was the verify's; hand it back to whatever the dialog was watching
      // before, so a run (or a draining stage 4) does not stay frozen after it (I8).
      if (!_uxImWatch && _uxImLastStatus) {
        if (_uxImLastStatus.state === "running") _uxImWatchQueue();
        else if (_uxImStage4Owed(_uxImRx)) _uxImWatchReindex();
      }
    }

    // R800 (row 340): a backup's signature is checked against a key the same file carries, so it shows
    // only that the content is unchanged since that key signed it -- never where the backup came from.
    // The one comparison the app can make is with its OWN key: "this installation" or "another
    // installation" (a plain fact, never a warning). Plain text: callers escape it.
    function backupSignerWords(signedBy, key, t, tf) {
      const k = String(key || "");
      const fp = "\u2068" + k.slice(0, 16) + "\u2069";
      // Row 345: "Not signed" only where the record is known to be unsigned; a stored record that
      // cannot tell unsigned from a signature that did not match reads "No verified signature".
      if (signedBy === "bad-signature") return t("Signature does not match its content");
      if (signedBy === "unsigned") return t("Not signed");
      if (!/^[0-9a-f]{64}$/i.test(k)) return t("No verified signature");
      if (signedBy === "this-installation") return tf("Signed by this installation, key {fp}", { fp });
      if (signedBy === "another-installation") return tf("Signed by another installation, key {fp}", { fp });
      return tf("Signed by key {fp}", { fp });
    }
    function backupSignatureWords(state, signedBy, key, t, tf) {
      if (state === "verified") return t("Content unchanged since it was signed") + " \u00b7 " + backupSignerWords(signedBy, key, t, tf);
      if (state === "bad-signature") return t("Signature does not match its content");
      if (!state || state === "unsigned" || String(state).startsWith("not-applicable")) return t("Not signed");
      return String(state);
    }

    // Row 348: each verify problem said in the reader's language. The server sends a
    // stable code + params beside its English line (`problem_codes`, same order as
    // `problems`); the frame is keyed x12, the params (member/volume names, an
    // exception's own words) are data and render translate="no". An unknown code, or a
    // report from an older server with no codes, falls back to the English line.
    const BACKUP_PROBLEM_FRAMES = {
      "manifest-unsigned": "The volume index is not signed, so it cannot be relied on (a backup made by an older version, an interrupted finish, or a change after it was written). Re-run the backup.",
      "manifest-bad-signature": "The volume index's signature does not match its content, so it cannot be relied on (an interrupted finish, or a change after it was written). Re-run the backup.",
      "bad-volumes": "Corrupt or missing data volumes: {volumes}",
      "bad-parity": "Corrupt parity volumes: {volumes}. The data may be intact, but protection is reduced: re-run the backup to regenerate parity.",
      "member-volume-unindexed": "Member {member} refers to a volume missing from the index: {volume}",
      "passphrase-mismatch": "The passphrase does not match this volume set.",
      "passphrase-unchecked": "Could not check the passphrase for this backup: the passphrase check stored in its list of volumes does not open with the passphrase given, and that list could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a changed backup.",
      "member-decrypt-failed": "Member {member} could not be decrypted: {reason}",
      "member-checksum-mismatch": "Member {member} failed its whole-content checksum.",
      "envelope-mismatch": "The signed inner envelope does not match the volume index.",
    };
    // R803: the four R795 reasons a passphrase could not be checked. They are fixed sentences, said in the reader's
    // language (R795's own keys); any other reason text stays the server's words. Pinned to the Python constants by
    // tests/test_backup_passphrase_verify_r803.py.
    const BACKUP_PASS_REASONS = [
      "this backup has no signature",
      "its signature does not match its list of volumes",
      "this backup was signed by another installation (for example another computer), so this one cannot confirm its list",
      "this installation's own signing key could not be read",
    ];
    function backupProblemHtml(raw, coded, tf) {
      const frame = coded && typeof coded === "object"
        && Object.prototype.hasOwnProperty.call(BACKUP_PROBLEM_FRAMES, coded.code) ? BACKUP_PROBLEM_FRAMES[coded.code] : undefined;
      if (typeof frame !== "string") return esc(String(raw == null ? "" : raw));
      const params = (coded.params && typeof coded.params === "object") ? coded.params : {};
      const marks = {};
      for (const k of Object.keys(params)) marks[k] = "\u0001" + k + "\u0002";
      return esc(String(tf(frame, marks))).replace(/\u0001(\w+)\u0002/g, (m, k) => {
        if (!Object.prototype.hasOwnProperty.call(params, k)) return m;
        const v = String(params[k]);
        // a known R795 reason is a sentence of ours, translated; everything else is data
        if (k === "reason" && coded.code === "passphrase-unchecked" && BACKUP_PASS_REASONS.includes(v)) return esc(String(tf(v)));
        return `<bdi translate="no">${esc(v)}</bdi>`;
      });
    }

    function _uxRenderVerify(host, rep, t) {
      if (!rep || typeof rep !== "object" || rep.ok === undefined) {
        host.innerHTML = `<span class="muted">${esc(t("No verification report was returned."))}</span>`;
        return;
      }
      const lines = [];
      lines.push(rep.ok === true
        ? `<b style="color:var(--ok)">✓ ${esc(t("Backup verified — the set is complete and intact."))}</b>`
        : `<b style="color:var(--err)">✗ ${esc(t("Verification found problems:"))}</b>`);
      if (typeof rep.volumes === "number") {
        host.dataset.ok = String(rep.ok);
        const tfv = (window.OOI18N && OOI18N.tf)
          ? OOI18N.tf
          : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
        // The count in a keyed frame (R14) and the signature through the shared label
        // frame (R2): "5 volumes" welded a raw count to an English noun, and "signature:"
        // carried its own colon.
        const nVol = rep.volumes === 1 ? tfv("{n} volume", { n: fmtNum(1, 0) }) : tfv("{n} volumes", { n: fmtNum(rep.volumes, 0) });
        // R800: what the signature shows (the content is unchanged since it was signed) and whose
        // key signed it, compared with this installation's own -- never a claim of origin.
        lines.push(`<div class="muted">${esc(nVol)} · <bdi>${esc(backupSignatureWords(rep.signature, rep.signed_by, rep.signer_key, t, tfv))}</bdi>${rep.decrypted ? " · " + esc(t("decrypted & checked")) : ""}</div>`);
      }
      const probs = Array.isArray(rep.problems) ? rep.problems : [];
      const codes = Array.isArray(rep.problem_codes) && rep.problem_codes.length === probs.length ? rep.problem_codes : [];
      const tfp = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      // padding-inline-START (I-4's class): in RTL the bullets sit on the right.
      if (probs.length) lines.push(`<ul style="margin:4px 0 0;padding-inline-start:18px" data-i18n-dyn>${probs.map((p, i) => `<li>${backupProblemHtml(p, codes[i], tfp)}</li>`).join("")}</ul>`);
      // Row 350: whole keyed frames, not "label + raw value" fragments -- the names are data,
      // isolated (<bdi translate="no">) so a right-to-left name cannot reorder the line, and the
      // counts go through fmtNum and the plural forms.
      if (rep.bad_volumes && rep.bad_volumes.length || (rep.missing_volumes && rep.missing_volumes.length)) {
        const bad = (rep.bad_volumes || []).concat(rep.missing_volumes || []);
        const rec = rep.recoverable ? esc(t("recoverable from parity")) : esc(t("NOT recoverable — the backup is incomplete"));
        const names = bad.map((b) => `<bdi translate="no">${esc(String(b))}</bdi>`).join(", ");
        lines.push(`<div style="color:var(--err)">${_uxVerifyFrameHtml(tfp, "Corrupt or missing volumes: {names}", { names })} — ${rec}</div>`);
      }
      if (rep.parity && typeof rep.parity === "object") {
        // A count the report did not carry is left out, never drawn as a dash inside a recoverability claim.
        const nPar = Number(rep.parity.volumes), nLeft = Number(rep.parity.tolerance_remaining);
        const parts = [];
        if (Number.isFinite(nPar)) parts.push(esc(tfp("Parity volumes: {n}", { n: fmtNum(nPar, 0) })));
        if (Number.isFinite(nLeft)) parts.push(esc(nLeft === 0
          ? tfp("No more volumes can be lost: any further loss cannot be rebuilt from parity.")
          : tfp("Up to {n} more volumes can be lost and rebuilt from parity.", { n: fmtNum(nLeft, 0) })));
        if (parts.length) lines.push(`<div class="muted">${parts.join(" · ")}</div>`);
      }
      if (rep.method) lines.push(`<div class="hint" style="margin-top:4px">${esc(t("Method:"))} ${ooSaidHtml(rep, "method")}</div>`);
      // Row 350: every word in this panel is rendered here, in the active language, so the walker
      // keeps out (it would cache the translated text as "the English" and freeze it), and the
      // report is kept so a language switch repaints it from memory -- never a fetch. Both live on a
      // panel of its own inside the host, never on the host: the host is shared (import summary,
      // "Verification failed", every clear), and whatever else is written there replaces the panel
      // and its report with it, so a switch can never bring an old verdict back over newer text.
      host.innerHTML = `<div data-oo-verify="" data-i18n-dyn="">${lines.join("")}</div>`;
      const panel = host.firstElementChild;
      if (panel) panel._ooVerifyRep = rep;
    }
    // One tf() frame with some values already HTML (isolated names): the frame is escaped whole and
    // each marked slot is filled after, in one pass, so a value is never re-scanned.
    function _uxVerifyFrameHtml(tf, frame, htmlVars) {
      const marks = {};
      for (const k of Object.keys(htmlVars)) marks[k] = "\u0001" + k + "\u0002";
      return esc(String(tf(frame, marks))).replace(/\u0001(\w+)\u0002/g, (m, k) =>
        Object.prototype.hasOwnProperty.call(htmlVars, k) ? htmlVars[k] : m);
    }
    // Row 350: the oo:langchange repaint (app-boot.js). Redraws each verify panel still on the page
    // from the report it holds, in its own host; a panel something else replaced is gone with its report.
    function _uxVerifyRepaint() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      document.querySelectorAll("[data-oo-verify]").forEach((panel) => {
        const host = panel.parentNode;
        if (panel._ooVerifyRep && host) _uxRenderVerify(host, panel._ooVerifyRep, t);
      });
    }

    // THE Q701-NOTE TRUST TOGGLE, import half. Seeded from the operator's stored
    // first-launch answer so the control opens on the choice they already made, and
    // overriding it here changes THIS import only -- the stored default is untouched,
    // because an import is not the place to silently re-answer a setting.
    async function _uxImTrustRow(applies) {
      // Row 1085: the sample-checked carry rides the same condition (a corpus or legacy backup), and is never ticked for the person.
      const sampleRow = document.getElementById("ux-imp-sample-row");
      if (sampleRow) sampleRow.style.display = applies ? "block" : "none";
      const row = document.getElementById("ux-imp-trust-row");
      const box = document.getElementById("ux-imp-trust");
      if (!row || !box) return;
      row.style.display = applies ? "block" : "none";
      if (!applies) return;
      try {
        const s = await api("/api/settings");
        box.checked = s.trust_backup_fetch_history !== false;
      } catch (e) {
        // Unreadable settings: fall back to the SHIPPED default rather than to
        // whatever the box happened to hold, so the control never shows a choice
        // nobody made. Mirrors resolve_trust_fetch_history's own fallback.
        box.checked = true;
      }
    }

    // Row 1085 (R1041): true only when the row is shown and the person ticked it.
    function _uxImSample() {
      const row = document.getElementById("ux-imp-sample-row");
      const box = document.getElementById("ux-imp-sample");
      return !!(row && box && row.style.display !== "none" && box.checked);
    }

    // null when the row is hidden -- "this import did not choose", which the server
    // resolves to the stored answer. Never a bool read off an invisible checkbox.
    function _uxImTrust() {
      const row = document.getElementById("ux-imp-trust-row");
      const box = document.getElementById("ux-imp-trust");
      if (!row || !box || row.style.display === "none") return null;
      return !!box.checked;
    }

    // The import checklist's large-data row (row 293). Each category by the export checklist's own label with a keyed
    // file count ("wiki 3 · maps 1" was English in every locale). A category with folders or files the scan was refused
    // reads "at least N files", with the reason on the hover; links are never restored (a restore refuses every link),
    // so they are not counted, and the hover says so.
    // R784: why the Hugging Face cache folder on this computer cannot take a restore (fixed codes).
    function _hfTargetWhy(code, t) {
      return ({
        "not-a-folder": t("its path is taken by something that is not a folder"),
        "not-writable": t("its folder cannot be written to"),
      })[code] || t("its folder could not be worked out");
    }
    // R784: where the Hugging Face models go on THIS computer, said on the checklist before the person
    // chooses (the real folder, as it resolves here), or why they cannot be restored here. And, for a
    // backup made before it recorded which cache folder it read, what that older backup may be missing.
    function _uxImHfNote(b, hf, t) {
      if (!b || !b.hf_models || !(b.hf_models.count > 0)) return "";
      const notes = [];
      const ltrPath = () => `<bdi dir="ltr" style="overflow-wrap:anywhere">${esc(hf.path)}</bdi>`;
      if (hf && hf.refused) {
        // The folder rides along when known, so the person knows which one to fix.
        notes.push(esc(ooLabelText(t("Hugging Face models will not be restored on this computer"), _hfTargetWhy(hf.refused, t)))
          + (hf.path ? " " + ltrPath() : ""));
      } else if (hf && hf.path) {
        notes.push(esc(ooLabelText(t("Hugging Face models are restored to"), "\u0001")).replace("\u0001", () => ltrPath()));
      }
      if (b.hf_models.layout_unrecorded) {
        notes.push(esc(t("This backup was made before it recorded which Hugging Face cache folder it read: if that computer's cache folder was not named “hub”, its models are not in this backup.")));
      }
      return notes.map((n) => `<div class="muted" style="font-size:12px;margin-inline-start:28px">${n}</div>`).join("");
    }
    // R787: an encrypted artifact that carries Hugging Face models. They are restored only when ticked
    // here, never by default; the folder they go to on THIS computer (or why they cannot go there) is
    // said beside the tick, and an artifact made before it recorded its cache layout says what it may miss.
    function _uxImArtifactHfRow(corpus, hf, t, tfs, paren) {
      const n = (corpus || []).reduce((a, c) => a + ((c && c.hf_models && c.hf_models.count) || 0), 0);
      const old = (corpus || []).some((c) => c && c.hf_models && c.hf_models.layout_recorded === false);
      return _uxImHfTick("ux-i-corpus-hf", n, old, hf, t, tfs, paren);
    }
    // One unticked box for N model files, with the folder they go to here (or why not) and the older-backup note.
    function _uxImHfTick(id, n, old, hf, t, tfs, paren) {
      if (!n) return "";
      const files = n === 1 ? tfs("{n} file", { n: fmtNum(n, 0) }) : tfs("{n} files", { n: fmtNum(n, 0) });
      const off = hf && hf.refused ? " disabled" : "";
      return `<label class="switch" style="margin:0;margin-inline-start:28px"><input type="checkbox" id="${id}"${off}> ${esc(t("Also restore the Hugging Face models this backup carries"))} <span class="muted">${paren(esc(files))}</span></label>`
        + _uxImHfNote({ hf_models: { count: n, layout_unrecorded: old } }, hf, t);
    }
    function _uxImBlobRow(b, t, tfs, paren) {
      const parts = [], why = [];
      const files = (n) => (n === 1 ? tfs("{n} file", { n: fmtNum(n, 0) }) : tfs("{n} files", { n: fmtNum(n, 0) }));
      const UNREAD = t("Some files or folders here could not be read, so this count includes only the ones that could.");
      const LINKS = t("Links in this backup folder are not counted: a restore never follows a link, so they are never restored.");
      const LAYOUT = t("Files in the model folder outside the model cache's own layout are not counted and never restored: a restore places only what a backup writes there.");
      const SHAPE = t("Files whose names are not ones the app writes for that kind of data are not counted and never restored: a restore places only the files the app itself makes there.");
      const LINKED = t("This folder in the backup is a link, and a restore never follows a link, so nothing in it will be restored. To restore it, copy the real folder into the backup in place of the link.");
      const UNLISTED = t("Some files here are not listed in this backup's current manifest; they may come from an earlier or interrupted backup pass. They are restored like the others, without a recorded checksum to check them against. Anyone who can write to this backup folder could also have placed them there, or listed files of their own: the manifest carries its own signing key.");
      const cat = (c, label) => {
        if (!c) return;
        // R779: a category folder that is a link restores nothing; said on the row, the remedy on hover.
        const value = (c.linked && !c.count) ? t("a link, not restored")
          : (c.unread_entries ? t("at least") + " " : "") + files(c.count || 0);
        // R780: files the backup's current manifest does not list, said on the row with the count.
        const unlistedPart = c.unlisted ? " " + tfs("({n} not in the manifest)", { n: fmtNum(c.unlisted, 0) }) : "";
        parts.push(ooLabelText(t(label), value + unlistedPart));
        if (c.unlisted && !why.includes(UNLISTED)) why.push(UNLISTED);
        if (c.refused_layout && !why.includes(LAYOUT)) why.push(LAYOUT);
        if (c.refused_shape && !why.includes(SHAPE)) why.push(SHAPE);  // row 621
        if (c.linked && !why.includes(LINKED)) why.push(LINKED);
        if (c.unread_entries && !why.includes(UNREAD)) why.push(UNREAD);
        if (c.refused_links && !why.includes(LINKS)) why.push(LINKS);
      };
      cat(b.wiki, "Wikipedia dumps");
      cat(b.maps, "Offline maps");
      // R777: the Ollama store and the Hugging Face cache are one "LLM models" line, as on export.
      const llm = [b.models, b.hf_models].filter(Boolean);
      cat(llm.length < 2 ? llm[0] : {
        count: llm[0].count + llm[1].count, bytes: llm[0].bytes + llm[1].bytes,
        unread_entries: (llm[0].unread_entries || 0) + (llm[1].unread_entries || 0),
        unlisted: (llm[0].unlisted || 0) + (llm[1].unlisted || 0),
        refused_links: (llm[0].refused_links || 0) + (llm[1].refused_links || 0),
        refused_layout: (llm[0].refused_layout || 0) + (llm[1].refused_layout || 0),
        refused_shape: (llm[0].refused_shape || 0) + (llm[1].refused_shape || 0),
        linked: (llm[0].linked || 0) + (llm[1].linked || 0),
      }, "LLM models");
      const hover = why.length ? ` title="${esc(why.join(" "))}"` : "";
      // Said on the row, not only on hover: a restore adds, it never replaces a file already there.
      const keep = `<div class="muted" style="font-size:12px;margin-inline-start:28px">${esc(t("A file already in your data folders is kept as it is: a restore never overwrites it, and never downloads anything."))}</div>`;
      return `<label class="switch" style="margin:0"${hover}><input type="checkbox" id="ux-i-blobs" checked> ${esc(t("Restore large data"))} <span class="muted">${paren(esc(parts.join(" · ")))}</span></label>${keep}`;
    }
    // Folders the scan walk was refused (row 293): said on screen, since whatever they hold is not listed.
    function _uxImUnreadNote(n, t, tfs) {
      return esc(n === 1 ? t("1 folder here could not be read, so anything inside it is not listed.")
        : tfs("{n} folders here could not be read, so anything inside them is not listed.", { n: fmtNum(n, 0) }));
    }

    async function _uxImScan(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const src = (document.getElementById("ux-imp-src").value || "").trim();
      if (!src) { toast(t("Enter a folder to scan."), "err"); return; }
      const st = document.getElementById("ux-imp-status");
      const box = document.getElementById("ux-imp-checklist");
      document.getElementById("ux-imp-summary").replaceChildren();
      _uxImSummaryArgs = null;
      // A new scan is a new import in the making, so a FINISHED run's rows and its
      // "Import failed:" line go with the old checklist (2026-09-28 walk): left in place
      // they sat under the new folder's checklist as if they described it. A run still
      // going keeps its rows -- they are live, and Stop lives among them.
      if (!(_uxImLastStatus && _uxImLastStatus.state === "running")) {
        _uxImResetRunView();
        if (_uxImWatch !== "verify") {   // a Verify in flight keeps its chain and its line
          _uxImStopChain();
          const pr = document.getElementById("ux-imp-progress");
          if (pr) pr.replaceChildren();
        }
      }
      ooLive(st, () => t("Scanning…")); box.replaceChildren(); _uxImChecklistArgs = null; btn.disabled = true;
      try {
        const r = await api("/api/backup/import-scan?path=" + encodeURIComponent(src));
        const f = r.found || {};
        const corpus = Array.isArray(f.corpus) ? f.corpus : (f.corpus ? [f.corpus] : []);
        const tfs = (window.OOI18N && OOI18N.tf)
          ? OOI18N.tf
          : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
        // Row 366: the checklist is drawn by _uxImPaintChecklist into its own node, which the language switch draws again
        // with every tick kept; what follows it in the box (the leftover-copies notes) has live lines of its own.
        const rowsHost = document.createElement("div");
        box.append(rowsHost);
        _uxImChecklistArgs = { f, host: rowsHost };
        const count = _uxImPaintChecklist();
        _uxImLeftoverPlaintext(box, corpus, tfs);
        const ltr = (s) => `<bdi dir="ltr" style="overflow-wrap:anywhere">${esc(s)}</bdi>`;
        // A passphrase is needed for the encrypted corpus AND for legacy archives.
        const needsPass = corpus.length > 0 || (f.legacy_backup && f.legacy_backup.length > 0);
        document.getElementById("ux-imp-pass-row").style.display = needsPass ? "block" : "none";
        _uxImKeyRows(corpus, f.legacy_backup || [], ltr);
        // The Q701-note toggle: offered only when this scan found something that CAN
        // carry a scraping history. `needsPass` is the same predicate for the same
        // reason -- a corpus or legacy archive -- but it is read separately here so a
        // future plaintext backup does not silently hide the toggle with the passphrase.
        await _uxImTrustRow(corpus.length > 0 || (f.legacy_backup && f.legacy_backup.length > 0));
        document.getElementById("ux-imp-run").disabled = count === 0;
        if (count) ooLive(st, () => t("What do you want to import?")); else st.replaceChildren();
        _uxImFound = f; _uxImSrc = src;
      } catch (e) {
        ooLive(st, () => t("Scan failed:") + " " + (e.message || e));
        console.error("ux import scan", e);
      }
      btn.disabled = false;
    }

    // Row 366: what the import checklist was drawn from (the scan's findings and the node it is drawn in), so the language
    // switch draws it again in place. Null until a scan has drawn one, and again once a new scan starts.
    let _uxImChecklistArgs = null;

    // The import checklist, from the scan's findings, in the current language. A redraw keeps every tick and field the
    // operator has set (read by id before, put back after), so a language switch never changes what will be imported.
    // Returns how many importable rows it drew.
    function _uxImPaintChecklist() {
      const a = _uxImChecklistArgs;
      if (!a || !a.host) return 0;
      const f = a.f;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tfs = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const kept = {};
      for (const el of a.host.querySelectorAll("input[id], select[id]")) {
        kept[el.id] = el.type === "checkbox" || el.type === "radio" ? { checked: el.checked } : { value: el.value };
      }
      const rows = [];
      const corpus = Array.isArray(f.corpus) ? f.corpus : (f.corpus ? [f.corpus] : []);
      // Every bracket on this checklist is the keyed "({text})" frame, as on the export
      // side's (J-3): welded ASCII brackets put "(加密卷 …)" around Chinese text, where
      // the locale writes （…）. The frame is filled with a marker and escaped, then the
      // marker is swapped for the (already escaped) HTML, so a file name can ride inside
      // it as an LTR isolate: in Arabic "2 .eml" drew as "eml. 2" (J-2's rule for names).
      const paren = (html) => esc(tfs("({text})", { text: "\u0001" })).replace("\u0001", () => html);
      const ltr = (s) => `<bdi dir="ltr" style="overflow-wrap:anywhere">${esc(s)}</bdi>`;
      if (corpus.length) {
        const nv = corpus.reduce((a, c) => a + (c.volumes || 0), 0);
        // Counts as keyed one/many frames through fmtNum (R14).
        const bits = [t("encrypted volumes — additive, nothing you already have is overwritten")];
        if (nv) bits.push(nv === 1 ? tfs("{n} volume", { n: fmtNum(1, 0) }) : tfs("{n} volumes", { n: fmtNum(nv, 0) }));
        if (corpus.length > 1) bits.push(tfs("{n} sets", { n: fmtNum(corpus.length, 0) }));
        rows.push(`<label class="switch" style="margin:0"><input type="checkbox" id="ux-i-corpus" checked> ${esc(t("Restore corpus backup"))} <span class="muted">${paren(esc(bits.join(" · ")))}</span></label>`
          + _uxImArtifactHfRow(corpus, f.hf_target, t, tfs, paren));
      }
      if (f.legacy_backup && f.legacy_backup.length) {
        const n = f.legacy_backup.length;
        // One key per number (R14): an English "s" was welded onto the TRANSLATED label.
        const legacy = n === 1 ? t("Restore legacy backup file") : t("Restore legacy backup files");
        rows.push(`<label class="switch" style="margin:0"><input type="checkbox" id="ux-i-legacy" checked> ${esc(legacy)} <span class="muted">${paren(`${esc(fmtNum(n, 0))} · ${f.legacy_backup.map(x => ltr(x.name)).join(", ")}`)}</span></label>`);
      }
      // R787 reads: the models a folder backup carries ask for their own tick too, never by default.
      if (f.blobs) rows.push(_uxImBlobRow(f.blobs, t, tfs, paren) + _uxImHfTick("ux-i-blobs-hf",
        (f.blobs.hf_models && f.blobs.hf_models.count) || 0, !!(f.blobs.hf_models && f.blobs.hf_models.layout_unrecorded), f.hf_target, t, tfs, paren));
      if (f.newsletters) rows.push(`<label class="switch" style="margin:0"><input type="checkbox" id="ux-i-eml" checked> ${esc(t("Import newsletters"))} <span class="muted">${paren(ltr(`${fmtNum(f.newsletters.count, 0)}${f.newsletters.capped ? "+" : ""} .eml`))}</span></label>`);
      const notes = [];
      // Row 293: folders the scan was refused are said on screen; whatever they hold is not listed above.
      if (f.unread_folders) notes.push(_uxImUnreadNote(f.unread_folders, t, tfs));
      if (f.source_csv) notes.push(esc(t("Source CSV found — import it from the Sources panel for now.")) + " " + paren(f.source_csv.map(ltr).join(", ")));
      a.host.innerHTML = (rows.join("") || `<span class="muted">${esc(t("Nothing importable found in this folder."))}</span>`)
        + (notes.length ? `<p class="muted" style="margin:4px 0 0">${notes.join("<br>")}</p>` : "");
      for (const [id, v] of Object.entries(kept)) {
        const el = a.host.querySelector("#" + CSS.escape(id));
        if (el) Object.assign(el, v);
      }
      return rows.length;
    }

    // R686: an import interrupted before this release decrypted each volume to "<volume>.plain" INSIDE the backup
    // folder and removed it after; a crash in between left that unencrypted copy on the backup drive. The scan
    // names them; this says so plainly and offers to remove them. Nothing is deleted without the operator's yes.
    function _uxImLeftoverPlaintext(box, corpus, tfs) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      for (const set of corpus) {
        const names = Array.isArray(set.leftover_plaintext) ? set.leftover_plaintext : [];
        if (!names.length) continue;
        const p = document.createElement("p");
        p.className = "card-caveat";
        p.style.margin = "6px 0 0";
        const msg = document.createElement("span");
        // Row 366: the note and the button are kept renders, drawn again in the language the operator switches to.
        ooLive(msg, () => (names.length === 1
          ? t("An earlier import that was interrupted left 1 unencrypted copy of a backup volume in this folder. Anyone with this drive can read it.")
          : tfs("An earlier import that was interrupted left {n} unencrypted copies of backup volumes in this folder. Anyone with this drive can read them.", { n: fmtNum(names.length, 0) })) + " ");
        msg.title = names.join(", ");
        const b = document.createElement("button");
        b.type = "button";
        b.className = "btn";
        ooLive(b, () => t("Remove the unencrypted copies"));
        b.addEventListener("click", async (ev) => {
          // the person's own click only (the trust rule of oo-on.js, R692): a script's b.click() removes nothing
          if (!ev || ev.isTrusted !== true) return;
          if (!confirm(t("Remove these unencrypted copies from the backup folder? The backup's encrypted volumes are not touched.") + "\n\n" + names.join("\n"))) return;
          b.disabled = true;
          try {
            const r = await api("/api/backup/import-scan/remove-leftover-plaintext", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ path: set.path, names, confirm: true }),
            });
            const n = (r && Array.isArray(r.removed)) ? r.removed.length : 0;
            const failed = (r && Array.isArray(r.failed)) ? r.failed : [];
            ooLive(msg, () => (n === 1 ? t("Removed 1 unencrypted copy.") : tfs("Removed {n} unencrypted copies.", { n: fmtNum(n, 0) }))
              + (failed.length ? " " + t("Could not remove these copies, which may be open in another program:") + " " + failed.join(", ") + " " : ""));
            if (failed.length) {
              b.disabled = false;
            } else {
              b.remove();
            }
          } catch (e) {
            ooLive(msg, () => t("Could not remove the unencrypted copies:") + " " + (e.message || e) + " ");
            b.disabled = false;
          }
        });
        p.append(msg, b);
        box.appendChild(p);
      }
    }

    // The RUN. Field remarks 2026-07-29 remark 2: this used to be a client-side loop
    // over the discovered items, POSTing each in turn and writing every one of them into
    // the same bar behind a constant "Corpus" prefix. That shape made four things
    // structurally impossible -- per-item identity, a Stop, survival of a reload, and a
    // single exclusive collection window across the run. So the sequencing now lives on
    // the server (/api/backup/import-queue) and this function only BUILDS the plan and
    // renders what the server reports.
    async function _uxImRun(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const src = _uxImSrc, f = _uxImFound || {};
      const summaryEl = document.getElementById("ux-imp-summary");
      summaryEl.replaceChildren();
      const cb = (id) => { const el = document.getElementById(id); return el && el.checked; };
      const corpus = Array.isArray(f.corpus) ? f.corpus : (f.corpus ? [f.corpus] : []);
      const legacy = f.legacy_backup || [];
      const blobRoots = f.blob_roots || (f.blobs ? [{ root: src, categories: Object.keys(f.blobs).map(k => ({ wiki: "wiki_dumps", maps: "osm_regions", models: "models", hf_models: "hf_models" }[k])).filter(Boolean) }] : []);
      const pass = document.getElementById("ux-imp-pass").value || "";
      // The volume corpus is ALWAYS encrypted -> a passphrase is required. A legacy
      // single-file archive may be plaintext, so its passphrase is optional here;
      // an encrypted one with an empty/wrong passphrase fails loudly at the backend.
      const corpusPass = (document.getElementById("ux-imp-corpus-pass") || {}).value || "";
      if (corpus.length && cb("ux-i-corpus") && !pass && corpus.some((c) => !_uxImOwnKeys(c.path).passphrase)) {
        toast(t("Enter the passphrase to restore the corpus."), "err"); return;
      }
      // Each volume set lives in its OWN folder (the scan returns the exact dir the
      // manifest is in) -- queue each with THAT path, never the scanned parent.
      const items = [];
      // The Q701-note answer for THIS import. Sent ONLY on the two kinds that carry a
      // scraping history; a blobs or newsletters item gets no field at all, so the
      // server sees `None` = "this import did not choose" and nothing is asserted on
      // their behalf. `_uxImTrust()` reads the checkbox only when the row is really
      // shown, so an unseen control can never speak for the operator.
      const trust = _uxImTrust();
      const sample = _uxImSample();
      if (corpus.length && cb("ux-i-corpus")) {
        // R787: only a tick the person made places the Hugging Face models an artifact carries.
        const hfTick = cb("ux-i-corpus-hf") === true;
        for (const c of corpus) items.push({ kind: "corpus", path: c.path, label: _uxImLabel(c.path, t("Corpus backup")), trust_fetch_history: trust, ...(sample ? { sample_checked_carry: true } : {}), ...(c.hf_models ? { place_hf_models: hfTick } : {}), ..._uxImOwnKeys(c.path) });
      }
      if (legacy.length && cb("ux-i-legacy")) {
        for (const lg of legacy) items.push({ kind: "legacy", path: lg.path, label: lg.name, trust_fetch_history: trust, ...(sample ? { sample_checked_carry: true } : {}), ..._uxImOwnKeys(lg.path) });
      }
      // R787 reads: the model cache is restored only when its own box was ticked, and that box alone
      // is enough; the other large-data categories follow the "Restore large data" box.
      const blobAll = cb("ux-i-blobs") === true, blobHf = cb("ux-i-blobs-hf") === true;
      if (blobRoots.length && (blobAll || blobHf)) {
        for (const br of blobRoots) {
          const cats = (br.categories || []).filter((c) => (c === "hf_models" ? blobHf : blobAll));
          if (cats.length) items.push({ kind: "blobs", path: br.root, label: t("Large data"), categories: cats });
        }
      }
      if (f.newsletters && cb("ux-i-eml")) items.push({ kind: "newsletters", path: src, label: t("Newsletters") });
      if (!items.length) { toast(t("Nothing selected to import."), "err"); return; }

      // A NEW RUN STARTS ON A BLANK RUN VIEW (2026-09-28 walk). Only a reopen reset these
      // surfaces, so an import started in the SAME opening as a failed one drew its first
      // rows under the failed run's: "2 failed · Failed", both backups red with their
      // error, "Analytics are complete" -- until the first tick replaced them, which is as
      // long as the busy-writer check and the start request take. Cleared at the click,
      // before either: the button is disabled while a run is in flight, so what goes here
      // is always a run that has ended. The chain is stopped too, or a stage-4 watch left
      // by the last run repaints that run's rows from its own status. The start line in
      // #ux-imp-progress is the only thing shown until the run reports.
      _uxImStopChain();
      _uxImResetRunView();
      const progEl = document.getElementById("ux-imp-progress");
      ooLive(progEl, () => t("Starting…"));  // row 366: every line of #ux-imp-progress here follows a language switch
      btn.disabled = true;

      // ASK before piling onto a running DB writer (2026-08-11). The Collect button
      // has always asked; the import never did, so a re-index quietly parked with no
      // word to the operator about why its counter stopped. The reassurance is the
      // point of asking here: the honest answer is "yes, and nothing is lost".
      // Row 1110: no longer asked here. While a job the person started writes to the corpus (or an export or a rebuild runs), the run
      // WAITS for it before each import and goes on by itself, its dialog saying what it waits for; the app's own background builds
      // pause for the import. So nothing is refused before the start for that reason any more.
      if (!await arbitrate(t("Import"), t("A running re-index pauses while the import runs and resumes afterwards — nothing is lost."))) {
        btn.disabled = false;
        if (progEl) progEl.replaceChildren();
        return;
      }
      const bgBtn = document.getElementById("ux-imp-bg");
      if (bgBtn) bgBtn.style.display = "";
      try {
        await api("/api/backup/import-queue/start", { method: "POST", body: JSON.stringify({ items, passphrase: pass, corpus_passphrase: corpusPass }) });
      } catch (e) {
        btn.disabled = false;
        if (bgBtn) bgBtn.style.display = "none";
        ooLiveHtml(document.getElementById("ux-imp-progress"), () => `<span style="color:var(--err)">${esc(t("Import failed:"))} ${esc(ooServerText(e.message || e))}</span>`);
        return;
      }
      if (progEl) progEl.replaceChildren();
      _uxImWatchQueue();
    }

    // ONE RUN, MANY BACKUPS, ANY PASSPHRASES (2026-11-15). The two fields above the list are typed once and used for
    // every backup; a backup locked with others gets its own pair here. An empty field means "the one above". The keys
    // are read at the click and sent once; the server keeps them in memory for the run and never stores them.
    function _uxImKeyRows(corpus, legacy, ltr) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = document.getElementById("ux-imp-keys-rows");
      const wrap = document.getElementById("ux-imp-keys-each");
      if (!box || !wrap) return;
      // Row 366: the field labels go in as their English keys, in attributes, so the i18n walker translates them and
      // translates them again on every switch (it reads title, placeholder and aria-label). The typed passphrases in
      // these fields are never redrawn.
      const all = corpus.map((c) => ({ path: c.path, name: _uxImLabel(c.path, ""), corpus: true }))
        .concat(legacy.map((lg) => ({ path: lg.path, name: lg.name, corpus: false })));
      box.replaceChildren();
      wrap.open = false;
      wrap.style.display = all.length > 1 ? "" : "none";
      if (all.length < 2) return;
      for (const b of all) {
        const row = document.createElement("div");
        const field = (cls, label) => {
          const i = document.createElement("input");
          Object.assign(i, { type: "password", autocomplete: "off", className: cls });
          i.setAttribute("placeholder", "Same as above");
          i.setAttribute("aria-label", label);
          i.setAttribute("title", label);
          i.style.cssText = "flex:1;min-width:8em";
          return i;
        };
        const name = document.createElement("div");
        const bdi = document.createElement("bdi");
        bdi.dir = "ltr";
        bdi.style.overflowWrap = "anywhere";
        // A folder name is the operator's data: marked translate="no" so the walker never turns a folder called
        // "Sources" into a translated word. A backup with no folder name gets the generic label as a kept render.
        if (b.name) { bdi.setAttribute("translate", "no"); bdi.append(b.name); }
        else ooLive(bdi, () => t("Corpus backup"));
        name.append(bdi);
        const fields = document.createElement("div");
        fields.style.cssText = "display:flex;gap:6px;flex-wrap:wrap";
        fields.append(field("ux-imp-own-pass", "Backup passphrase"));
        if (b.corpus) fields.append(field("ux-imp-own-corpus", "Corpus passphrase"));
        row.append(name, fields);
        row.dataset.path = b.path;
        box.appendChild(row);
      }
    }

    // The keys a backup gave of its own in the list above: {passphrase?, corpus_passphrase?}, empty fields left out.
    function _uxImOwnKeys(path) {
      for (const row of document.querySelectorAll("#ux-imp-keys-rows > div")) {
        if (row.dataset.path !== path) continue;
        const own = {};
        const p = row.querySelector(".ux-imp-own-pass");
        const c = row.querySelector(".ux-imp-own-corpus");
        if (p && p.value) own.passphrase = p.value;
        if (c && c.value) own.corpus_passphrase = c.value;
        return own;
      }
      return {};
    }

    // A backup set's folder name is its most useful identity (the maintainer's six
    // backups differ only by folder). Falls back to the generic label, never to a
    // blank row.
    function _uxImLabel(path, fallback) {
      const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
      return parts.length ? parts[parts.length - 1] : fallback;
    }

    // ── THE ONE POLL CHAIN (Q206 = a, R2) ──────────────────────────────────
    // ONE timer, ONE subject, ONE bar owner. Until 2026-09-16 the Import dialog had
    // two chains that both painted #ux-imp-bar: the generic 1200 ms job poller behind
    // Verify (_uxPoll) and the 1000 ms queue renderer. They never fought over the bar
    // by LUCK rather than by construction -- pressing Verify while a reattached run
    // was polling had both writing the same element on different clocks, which is the
    // overlapping/blinking R2 calls a defect. The subject is what makes one owner
    // structural: the chain polls whatever it is watching, and it can watch one thing.
    let _uxImPollTimer = null;     // THE timer. There is exactly one.
    let _uxImWatch = null;         // "verify" | "queue" | null -- the chain's subject
    let _uxImFails = 0;            // consecutive transport failures, for the backoff
    let _uxImSettle = null;        // {resolve, reject} for the verify mode's promise
    // THE GENERATION, and why the subject alone was not enough. Every (re)start and every
    // stop bumps it; a tick captures it on entry and abandons itself if it changed across
    // ANY await. Clearing `_uxImPollTimer` cancels a SCHEDULED tick, but a tick that is
    // mid-fetch has already nulled that variable, so it survived the clear -- and
    // `_uxImWatch !== subject` could not see it either, because a re-watch of the SAME
    // subject (Stop re-arms the queue watch; so does reopening the dialog on a live run)
    // leaves the subject identical. Two concurrent queue chains then both reached the
    // terminal branch: two "Import complete." toasts and a twice-rebuilt summary -- the
    // overlapping-messages defect this chain exists to have removed. Found 2026-09-16 by
    // an adversarial read, not by a test, which is why the fix is structural.
    let _uxImGen = 0;
    // What the result block was last drawn from, so a language switch can redraw it in
    // the new language without re-reading the queue (Y6).
    let _uxImSummaryArgs = null;

    // STAGE 4 RIDES THE SAME CHAIN, at its own cadence. The backlog read behind it is
    // LINEAR in the pending article count -- measured on a plaintext fixture, median
    // of five: 0.97 ms at 10,000 pending articles, 10.5 ms at 100,000, 101.9 ms at
    // 1,000,000 -- and the figure it returns moves on the scale of minutes, so putting
    // it on the 1 s tick would spend a tenth of a core on a number that cannot have
    // changed. Same chain, same timer, slower read.
    const _UX_IM_RX_INTERVAL_MS = 5000;
    let _uxImRx = null, _uxImRxAt = 0;
    // The last status the chain rendered. Held ONLY so a language switch can re-render
    // the interpolated surfaces from the same facts -- never polled from, never a
    // second source of truth: the chain overwrites it on every tick.
    let _uxImLastStatus = null;
    // WHICH PICTURE of that status the dialog is showing: "run" (a run watched live --
    // every row) or "fresh" (a reopened dialog: the quiet line, plus only what is still
    // unfinished -- see _uxImFreshView). null before either.
    let _uxImView = null;

    // JOB-STATE-AS-TRUTH for the START request (the property _uxStartThenPoll carries
    // for the export dialog): the POST returns AFTER the worker thread is spawned, so
    // a transport hiccup that loses the RESPONSE -- the request reached the server,
    // the job is running -- must not print a fatal "failed". On a start error consult
    // /status: a LIVE job (running|paused) proves the start landed and we fall through
    // to the chain; anything else re-throws so a real 400/409 still surfaces. NOT
    // "done": a just-started job cannot be instantly done, so a stale "done" here must
    // never mask a failed start as complete.
    //
    // THE JOB MUST BE THE ONE WE STARTED (2026-09-26, I8). The volumes manager runs ONE
    // job of three modes, and during an import that job is the import's own RESTORE -- so
    // a Verify refused with 409 found "a live job" here, fell through, and pointed the one
    // chain at the import's restore: the run's rows froze and "Verify:" narrated someone
    // else's merge. `mode`, when given, has to match as well as the state.
    async function _uxImStartGuarded(startCall, statusUrl, mode) {
      try {
        await startCall();
      } catch (e) {
        let st = null;
        try { st = await api(statusUrl); } catch (_) { throw e; }
        const s = (st && st.state) || "";
        if (!(s === "running" || s === "paused")) throw e;
        if (mode && (st && st.mode) !== mode) throw e;
      }
    }

    function _uxImStopChain() {
      if (_uxImPollTimer) clearTimeout(_uxImPollTimer);
      _uxImPollTimer = null;
      _uxImWatch = null;
      _uxImGen++;                  // an in-flight tick belongs to the old generation
    }

    // Point the chain at the import run and (re)start it.
    function _uxImWatchQueue() {
      _uxImWatch = "queue";
      _uxImFails = 0;
      _uxImGen++;
      if (_uxImPollTimer) { clearTimeout(_uxImPollTimer); _uxImPollTimer = null; }
      _uxImTick();
    }

    // Point the chain at STAGE 4 alone (2026-09-26, I1). The re-index outlives the run:
    // it only STARTS once the run's exclusive window has closed, so the queue's terminal
    // tick -- the last thing that ever read it -- saw at best the backlog before the drain
    // began, and the row froze there ("3,600 left" while 4,800 drained). Same timer, same
    // generation, its own subject, at the pace the backlog read can afford; it stops when
    // the re-index has nothing left or the dialog is closed.
    function _uxImWatchReindex() {
      _uxImWatch = "reindex";
      _uxImFails = 0;
      _uxImGen++;
      if (_uxImPollTimer) { clearTimeout(_uxImPollTimer); _uxImPollTimer = null; }
      _uxImPollTimer = setTimeout(_uxImTick, _UX_IM_RX_INTERVAL_MS);
    }

    // Stage 4's ONE read, shared by the queue tick, the reattach and the stage-4 watch so
    // they can never disagree about where it comes from. Unread is null -- the row then
    // SAYS it could not be read -- and never a zero.
    async function _uxImReadRx() {
      _uxImRxAt = Date.now();
      try { _uxImRx = await api("/api/backup/reindex-backlog/resume/status"); }
      catch (e) { _uxImRx = null; }
      return _uxImRx;
    }

    // Is stage 4 still OWED? Pure. Running, or a readable backlog above zero. An unread
    // status (null) or an unreadable backlog is NOT owed: it is unknown, and a row that
    // could only say "could not be read" on a page that is otherwise fresh adds nothing.
    function _uxImStage4Owed(rx) {
      if (!rx) return false;
      if (rx.state === "running" || rx.state === "paused") return true;
      const bk = rx.backlog || null;
      return !!(bk && bk.available !== false && Number(bk.articles_pending) > 0);
    }

    // What a REOPEN shows of a run that is not running (R1, Q201 = a -- and Q204/Q205,
    // which put stage 4 inside the import experience). Pure, so the decision is testable
    // apart from the DOM. A finished run is NOT re-rendered: the dialog is a fresh page
    // with one quiet line. Two facts may still stand beside that line, because both are
    // about work that has not finished rather than a report of work that has: an
    // INTERRUPTED run (its backups must be imported again -- the one thing a fresh page
    // must not swallow), and a stage 4 still draining ("resuming re-index").
    function _uxImFreshView(st, rx) {
      const running = !!(st && st.state === "running");
      const hasRun = !!(st && (st.items || []).length);
      return {
        full: running,
        interrupted: !running && hasRun && st.state === "interrupted",
        stage4: !running && hasRun && _uxImStage4Owed(rx),
        // Row 1231: the backups a finished run left out (their passphrase does not open them) stay named on a reopen, after a
        // background import or a restart, so the person can import them again with the right passphrase.
        leftOut: !running && hasRun && Array.isArray(st.left_out) && st.left_out.length > 0,
      };
    }

    // Point the chain at a volumes VERIFY job and resolve when it reaches a terminal
    // state. Returns the final status object, exactly as the old _uxPoll promise did,
    // so _uxImVerify's own error handling is unchanged.
    function _uxImWatchVerify() {
      if (_uxImPollTimer) { clearTimeout(_uxImPollTimer); _uxImPollTimer = null; }
      _uxImWatch = "verify";
      _uxImFails = 0;
      _uxImGen++;
      return new Promise((resolve, reject) => {
        _uxImSettle = { resolve, reject };
        _uxImTick();
      });
    }

    // ONE tick of the ONE chain. Polls the current subject, paints the bar, renders,
    // and schedules itself. Nothing else in this file owns #ux-imp-bar.
    async function _uxImTick() {
      _uxImPollTimer = null;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const subject = _uxImWatch;
      const gen = _uxImGen;
      if (!subject) return;
      const url = subject === "verify"
        ? "/api/backup/v2/volumes/status"
        : subject === "reindex"
          ? "/api/backup/reindex-backlog/resume/status"
          : "/api/backup/import-queue/status";
      let st = null;
      try {
        st = await api(url);
        _uxImFails = 0;
      } catch (e) {
        // JOB-STATE-AS-TRUTH: a dropped poll does not mean the job failed -- it keeps
        // running server-side. Back off and keep watching; only a backend-reported
        // terminal error is a failure. (Carried over verbatim from _uxPoll, which the
        // verify path used to reach; the property must not be lost with the chain.)
        _uxImFails++;
        if (subject === "verify" && _uxImFails > 40) {
          const settle = _uxImSettle; _uxImSettle = null; _uxImStopChain();
          if (settle) settle.reject(new Error(t("Lost contact with the backup job — check the task manager; it may still be running.")));
          return;
        }
        if (_uxImWatch !== subject || _uxImGen !== gen) return;  // superseded while we awaited
        // The top-bar pill says the read failed rather than keeping a stale figure (R775).
        if (subject === "queue" && typeof _ooImportPillPaint === "function") _ooImportPillPaint(null, true);
        if (subject === "reindex") {
          // Stage 4 is watched only for someone looking at it: no retries behind a
          // closed dialog.
          const dlg = document.getElementById("ux-import");
          if (!dlg || !dlg.open) { _uxImStopChain(); return; }
        }
        _uxImPollTimer = setTimeout(_uxImTick, Math.min(1200 * Math.pow(1.6, _uxImFails - 1), 15000));
        return;
      }
      if (_uxImWatch !== subject || _uxImGen !== gen) return;  // a newer chain owns the bar
      if (subject === "verify") { _uxImTickVerify(st, t); return; }
      if (subject === "reindex") { _uxImTickReindex(st, t); return; }
      await _uxImTickQueue(st, t, gen);
    }

    // One stage-4 tick: repaint stage 4 and the analytics statement from the run the
    // dialog is already showing (never a second queue read), and keep going while the
    // re-index still owes work and the dialog is open to see it.
    function _uxImTickReindex(rx, t) {
      _uxImRx = rx; _uxImRxAt = Date.now();
      const dlg = document.getElementById("ux-import");
      const st = _uxImLastStatus;
      if (!dlg || !dlg.open || !st) { _uxImStopChain(); return; }
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const only = _uxImView === "fresh" ? "reindex" : null;
      _uxImRenderStages(st, rx, t, tf, only);
      _uxImRenderStatements(st, rx, t, tf, only);
      if (_uxImStage4Owed(rx)) { _uxImPollTimer = setTimeout(_uxImTick, _UX_IM_RX_INTERVAL_MS); return; }
      _uxImStopChain();
    }

    function _uxImTickVerify(st, t) {
      const bar = document.getElementById("ux-imp-bar");
      const prog = document.getElementById("ux-imp-progress");
      const state = st.state || "";
      const view = _uxProgressView("volumes", st, t);
      _uxPaintBar(bar, view);
      // The locale's separator (R2), not an English colon welded after the label.
      ooLiveHtml(prog, () => ooLabelHtml(esc(t("Verify")), _uxProgressView("volumes", st, t).text));  // row 366: follows a switch
      if (state === "done" || state === "paused") {
        const settle = _uxImSettle; _uxImSettle = null; _uxImStopChain();
        if (settle) settle.resolve(st);
        return;
      }
      if (state === "error" || state === "cancelled") {
        const settle = _uxImSettle; _uxImSettle = null; _uxImStopChain();
        if (settle) settle.reject(new Error(st.error || view.text || state));
        return;
      }
      _uxImPollTimer = setTimeout(_uxImTick, 1200);
    }

    // Row 498 (R861 c): a sub-job that ended part way (paused, stopped or cancelled from its own job row) stopped the queue at its
    // item. Only a PAUSED sub-job has a Resume on its row; a stopped or cancelled one has none, so that line says to import the part
    // again. When items came after it, they were never run and passphrases are never stored, so the line says to queue them again;
    // for the last item that sentence would be false and is left out.
    function _uxPartWayLines(sm, t, hasLater) {
      if (!sm || !sm.paused_part_way) return [];
      const paused = sm.sub_state === "paused";
      if (hasLater) {
        return [paused
          ? t("Paused before it finished, so only part of it was imported. Resume this part from its row in the task manager. The items after it were not imported; add them to the queue again.")
          : t("Stopped before it finished, so only part of it was imported; import this part again. The items after it were not imported; add them to the queue again.")];
      }
      return [paused
        ? t("Paused before it finished, so only part of it was imported. Resume this part from its row in the task manager.")
        : t("Stopped before it finished, so only part of it was imported; import this part again.")];
    }

    // Row 498: whether any item comes after `it` in the queue (those were not run when the queue stopped at it).
    function _uxImHasLater(items, it) {
      const i = (items || []).indexOf(it);
      return i >= 0 && i < items.length - 1;
    }

    // The toast a run's end raises when the import window is closed, as [text, kind] or null. Pure, so the
    // choice is tested as it ships (row 1232).
    function _uxImEndToast(st, summaries, t) {
      // R778/R779: a run that left files out is never announced as complete, dialog open or not.
      if (st.state === "done" && (summaries || []).some((s2) => s2 && s2.incomplete)) return [t("Import incomplete — some files were not restored"), "err"];
      // Row 1231: a run that left backups out at its start is never announced as complete either.
      if (st.state === "done" && Array.isArray(st.left_out) && st.left_out.length) return [t("Import finished, some backups left out"), "err"];
      if (st.state === "done") return [t("Import complete."), undefined];
      if (st.state === "stopped") return [t("Import stopped."), undefined];
      if (st.state === "error") return [t("Import finished with errors."), "err"];
      return null;
    }
    async function _uxImTickQueue(st, t, gen) {
      // Stage 4 is a SEPARATE, resumable job that outlives this run, so its numbers
      // come from the job itself rather than from the queue (which would be reporting
      // on work it does not own). Paced; see _UX_IM_RX_INTERVAL_MS.
      // UNPACED ON THE TERMINAL TICK (2026-09-26, I1): the pacing usually made the last
      // tick skip the read, so the row the run ended on was up to five seconds old.
      const now = Date.now();
      if (st.state !== "running" || now - _uxImRxAt >= _UX_IM_RX_INTERVAL_MS) {
        await _uxImReadRx();   // unread: the row says so, never a zero
        // RE-GUARDED after ITS OWN await, not only after the caller's. A stale queue
        // tick resuming here rendered over whatever owned the bar and, on a terminal
        // status, called _uxImStopChain() -- which nulls the chain state whoever owns
        // it. A Verify started during that window was killed silently: its promise
        // never settled, so the button stayed disabled with no error, forever.
        if (gen !== undefined && (_uxImGen !== gen || _uxImWatch !== "queue")) return;
      }
      _uxImRenderQueue(st);
      if (st.state === "running") { _uxImPollTimer = setTimeout(_uxImTick, 1000); return; }
      // Terminal: surface the per-item reports through the SAME summary renderer the
      // single-archive path uses, so nothing about the outcome view changes.
      _uxImStopChain();
      const runBtn = document.getElementById("ux-imp-run");
      const stopBtn = document.getElementById("ux-imp-stop");
      const bgBtn = document.getElementById("ux-imp-bg");
      if (runBtn) runBtn.disabled = false;
      if (stopBtn) stopBtn.style.display = "none";
      if (bgBtn) bgBtn.style.display = "none";
      const summaries = [];
      for (const it of (st.items || [])) {
        const sm = it.summary || {};
        // Every item's OWN outcome travels with its numbers. Without this an item
        // that failed, was cancelled or was skipped still produced a summary object
        // ({} is truthy, so `rep.plan || {}` sailed straight into the plan branch)
        // and landed in the aggregate as a silent zero -- under a header that read
        // "Import successful". A six-backup run with two failures looked identical
        // to one with none.
        const base = { title: it.label, state: it.state, error: it.error, elapsed_s: it.elapsed_s, kind: it.kind,
          discarded_cause: it.discarded_cause };
        // An artifact this corpus had ALREADY merged completes in milliseconds with an
        // empty report. Its row read "nothing imported" -- true, and indistinguishable
        // from a backup that held nothing -- while the server's summary said WHEN and as
        // WHICH batch it was merged (R11). That answer travels with the row now.
        if (sm.skipped === "already-merged") {
          base.merged = {
            batch: sm.merged_as_batch, at: sm.merged_at,
            open_group: !!sm.in_open_checkpoint_group,
          };
        }
        if (it.kind === "corpus" || it.kind === "legacy") {
          const rep = sm.report || sm || {};
          const fmOut = _uxImArtifactFileLines(rep.file_members, t);
          // Row 1196: a custody log refused for its schema was left out; the rest of the backup was imported (said only
          // once the item is done: a held or discarded item's corpus did not reach the live one).
          if (_uxOutcome(it.state).ok && rep.custody && rep.custody.refused) {
            fmOut.lines.push(t("The backup's custody log was left out: it holds something this app does not make, so it was not read. The rest of the backup was imported."));
          }
          summaries.push({ ...base, plan: rep.plan || {}, ..._uxPlanExtras(rep),
            ...(fmOut.lines.length ? { caveat: fmOut.lines } : {}), ...(fmOut.incomplete ? { incomplete: true } : {}) });
        } else if (it.kind === "blobs") {
          // Counts as keyed one/many frames with a grouped number (R14): "3 restored"
          // welded a raw count to an English-ordered adjective that agrees with nothing.
          const TF = _uxDurTf();
          const nR = sm.restored || 0, nS = sm.skipped || 0;
          summaries.push({ ...base, tally: { restored: nR, skipped: nS },
            lines: [
              nR === 1 ? TF("{n} file restored", { n: fmtNum(nR, 0) }) : TF("{n} files restored", { n: fmtNum(nR, 0) }),
              nS === 1 ? TF("{n} file skipped", { n: fmtNum(nS, 0) }) : TF("{n} files skipped", { n: fmtNum(nS, 0) }),
            ],
            // A member the restore TURNED AWAY has to be readable in the artifact an
            // operator reads afterwards. This used to ride only on the recovered
            // last-completed summary (removed 2026-09-16 with R1); the queue's own
            // summary is the post-hoc artifact now, and it never carried it -- so the
            // fields travel through the queue item and are rendered here.
            // Row 498 (R861 c): a restore paused or cancelled from its own job row ended part way; it says so first.
            caveat: _uxPartWayLines(sm, t, _uxImHasLater(st.items, it)).concat(_fbRefusalLines(sm)),
            incomplete: !!sm.incomplete || !!sm.paused_part_way });
        } else if (it.kind === "newsletters") {
          const tl = sm.tally || {};
          const TF = _uxDurTf();
          const nSt = tl.stored || 0, nDu = tl.duplicate || 0, nEm = tl.empty || 0, nEr = tl.errors || 0;
          summaries.push({ ...base, tally: { stored: nSt, duplicate: nDu, empty: nEm, errors: nEr },
            lines: [
              nSt === 1 ? TF("{n} newsletter stored", { n: fmtNum(nSt, 0) }) : TF("{n} newsletters stored", { n: fmtNum(nSt, 0) }),
              nDu === 1 ? TF("{n} newsletter already present", { n: fmtNum(nDu, 0) }) : TF("{n} newsletters already present", { n: fmtNum(nDu, 0) }),
              nEm === 1 ? TF("{n} newsletter empty", { n: fmtNum(nEm, 0) }) : TF("{n} newsletters empty", { n: fmtNum(nEm, 0) }),
              nEr === 1 ? TF("{n} error", { n: fmtNum(nEr, 0) }) : TF("{n} errors", { n: fmtNum(nEr, 0) }),
            ],
            ...(sm.paused_part_way ? { caveat: _uxPartWayLines(sm, t, _uxImHasLater(st.items, it)), incomplete: true } : {}) });
        }
      }
      if (summaries.length) {
        _uxImSummaryArgs = {
          summaries,
          run: {
            state: st.state, elapsed_s: st.elapsed_s,
            items_done: st.items_done, items_total: st.items_total,
            // Row 1231: how many backups the run left out at its start (their passphrase does not open them).
            left_out: Array.isArray(st.left_out) ? st.left_out.length : 0,
            // The re-index job's own read, taken unpaced on this terminal tick (I1): the
            // backlog "Articles awaiting indexing" falls back to when no item carries a
            // hand-off snapshot (Y4).
            rx: _uxImRx,
          },
        };
        _renderImportSummary(document.getElementById("ux-imp-summary"), summaries, _uxImSummaryArgs.run);
      }
      // What just finished is now the LAST import (Y7), and a history list the operator
      // already opened in Settings -> Data gains its row (Y5). Both re-read the persisted
      // reports; neither is drawn from this run's in-memory state.
      try { _uxImLastLine(); } catch (_e) {}
      try {
        const h = document.getElementById("imp-history");
        if (h && h.innerHTML.trim()) loadImportHistory();
      } catch (_e) {}
      const dlg = document.getElementById("ux-import");
      if (dlg && !dlg.open) {
        const end = _uxImEndToast(st, summaries, t);
        if (end) toast(end[0], end[1]);
      }
      // The run is over; stage 4 is not (I1). Keep its row counting while someone can
      // see it -- the drain only starts once the run's window has closed.
      if (dlg && dlg.open && (_uxImStage4Owed(_uxImRx) || !_uxImRx)) _uxImWatchReindex();
    }

    const _UX_IM_STATE_LABEL = {
      queued: "Waiting", running: "Running", done: "Done", error: "Failed",
      cancelled: "Cancelled", skipped: "Skipped", stopped: "Stopped",
      interrupted: "Interrupted",
      // CHECKPOINT INTERVAL K. "Merged, not yet saved" is the whole distinction: the
      // articles are in this run's working copy and not in the corpus, so calling it
      // "Done" would claim a change that has not happened, and calling it "Running"
      // would claim work still going. Both states are unreachable at K = 1, where
      // every backup commits as it finishes; at the ruled K = 3 they are ordinary.
      staged: "Merged — not yet saved",
      discarded: "Discarded — import it again",
    };

    // Row 832 (DEC-2026-12-08-04): an item that was still STAGED when the app stopped reads back "interrupted" with the
    // cause "commit-not-recorded" (import_queue._load_persisted): its merge may already be in your corpus, the commit was
    // simply never recorded. It carries no error, so its row fell through to "nothing imported", which can be false.
    // Row 836: so does an item killed while running its own swap ("app-stopped-before-commit-recorded"): the swap may
    // have landed before the queue recorded it. A held item killed mid-merge carries no cause and keeps its words.
    // Pure: the sentence for THAT state only, "" for every other item. Its second half holds because a re-import of a
    // backup whose merge reached the corpus is skipped by digest before anything is staged (volume_job:
    // find_completed_import), and one whose swap never landed has nothing in the corpus to collide with.
    function _uxImLandingUnknownLine(it, t) {
      if (!it || it.state !== "interrupted") return "";
      if (it.discarded_cause !== "commit-not-recorded" && it.discarded_cause !== "app-stopped-before-commit-recorded") return "";
      return t("Interrupted by a restart before the result was recorded: this import may or may not have been saved. Importing it again is safe; anything already in your corpus is skipped.");
    }

    // Row 859: a newsletters import or a large-data copy the app stopped under reads "Interrupted" (row 844), and this is
    // what to do about it. Pure: the sentence for THAT state of those two kinds, "" for every other item. It holds because
    // a second import reads the same files again and stores only what is missing: a newsletter whose text or message id
    // is already stored is counted as already present (email.ingest_emails), a file already at its name is kept and
    // counted as skipped (folder_backup.restore_folder_backup), and neither replaces what is there. Not row 832's
    // sentence: that one speaks of an unknown save and of "your corpus", and a large-data copy is files.
    function _uxImAgainSafeLine(it, t) {
      if (!it || it.state !== "interrupted" || (it.kind !== "blobs" && it.kind !== "newsletters")) return "";
      return t("Importing it again is safe: what is already here is skipped, and nothing is overwritten.");
    }

    // The four stage rows, in order. `key` matches the backend's own (import_queue
    // ._stage_rows), so neither side invents a stage the other does not have.
    // The run states a stage row can carry that mean "this run ended without finishing",
    // beside the label table it is read with: a row in one of these is labelled from
    // _UX_IM_STATE_LABEL above, so the four words are the ones already shipped x12. The
    // backend's own set is `_ENDED` in import_queue._stage_rows.
    const _UX_IM_ENDED = { interrupted: 1, error: 1, cancelled: 1, stopped: 1 };
    // The RUN's own terminal states (import_queue: `_state` once the loop has left).
    // Named, not "anything but running", so a status that carries no state at all is
    // never read as a finished run.
    const _UX_IM_RUN_ENDED = { done: 1, error: 1, stopped: 1, interrupted: 1 };

    const _UX_IM_STAGE_LABEL = {
      verify_stage: "Check the backup and unpack it",
      merge_swap: "Merge it into your corpus and save",
      search_index: "Merge the search index",
      reindex: "Re-index the imported articles",
    };

    // ROWS PATCHED IN PLACE, keyed (Q206 = a). The old renderer wrote
    // `rows.innerHTML = items.map(...)` on every tick, so a six-item run replaced six
    // unchanged DOM subtrees once a second. The signature is what makes "unchanged"
    // checkable: identical signature, and the DOM is not touched at all.
    function _uxRowNode(host, key) {
      for (const el of host.children) {
        if (el.getAttribute && el.getAttribute("data-row-key") === key) return el;
      }
      return null;
    }
    function _uxPatchRow(host, key, sig, html) {
      let el = _uxRowNode(host, key);
      if (!el) {
        el = document.createElement("div");
        el.setAttribute("data-row-key", key);
        host.appendChild(el);
      }
      if (el.dataset.sig === sig) return el;   // unchanged: no write
      el.dataset.sig = sig;
      el.innerHTML = html;
      return el;
    }
    function _uxPruneRows(host, keys) {
      const want = {};
      for (const k of keys) want[k] = true;
      for (const el of Array.from(host.children)) {
        const k = el.getAttribute && el.getAttribute("data-row-key");
        if (k && !want[k]) el.remove();
      }
    }

    // Row 1231: the backups the run LEFT OUT at its start because their passphrase does not open them, named with the reason
    // and visible for as long as the run is shown, so the person can import them again with the right passphrase. Each name is
    // the person's data: isolated (<bdi>) so a right-to-left line cannot reorder it, and translate="no".
    function _uxImLeftOutHtml(st, t, tf) {
      const lo = Array.isArray(st && st.left_out) ? st.left_out : [];
      if (!lo.length) return "";
      // dir is left to the name itself, as the item rows do: a backup name is not a path.
      const named = (x) => `<bdi translate="no">${esc(String((x && x.label) || ""))}</bdi>`;
      const mark = "\u0001names\u0002";
      const lines = [];
      const wrong = lo.filter((x) => x && x.why === "wrong");
      if (wrong.length) {
        lines.push(esc(tf("Left out of this import because the passphrase is wrong: {names}. Nothing from these backups was imported, and the other backups did not wait for them. Import them again with the right passphrase.", { names: mark }))
          .replace(mark, () => wrong.map(named).join(", ")));
      }
      for (const x of lo.filter((y) => y && y.why === "unchecked")) {
        lines.push(esc(tf("Left out of this import: {name}. Its first volume does not open with the passphrase given, and its list of volumes could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a changed backup. Nothing from it was imported, and the other backups did not wait for it.", { name: mark, reason: t(String(x.reason || "")) }))
          .replace(mark, () => named(x)));
      }
      // Row 1250 (R1114): what each left-out backup took out of the run with it, named with it.
      for (const x of lo) {
        const w = Array.isArray(x && x.with) ? x.with : [];
        if (w.includes("large_data"))
          lines.push(esc(tf("Left out with {name}: the large data in its folder.", { name: mark })).replace(mark, () => named(x)));
        if (w.includes("hf_models"))
          lines.push(esc(tf("Left out with {name}: the Hugging Face models it carries.", { name: mark })).replace(mark, () => named(x)));
      }
      return lines.map((l) => `<div class="card-caveat">${l}</div>`).join("");
    }

    function _uxImRenderQueue(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const box = document.getElementById("ux-imp-queue");
      const rows = document.getElementById("ux-imp-queue-rows");
      const note = document.getElementById("ux-imp-queue-note");
      if (!box || !rows) return;
      const items = st.items || [];
      if (!items.length) { box.style.display = "none"; return; }
      box.style.display = "";
      const stopBtn = document.getElementById("ux-imp-stop");
      if (stopBtn) stopBtn.style.display = st.state === "running" ? "" : "none";
      const runBtn = document.getElementById("ux-imp-run");
      if (runBtn && st.state === "running") runBtn.disabled = true;
      // The run header: what it is doing overall + the collection statement (ruling 12).
      // The run's own keyed frame, its numbers grouped (R14): "3/6 imported" welded a
      // bare fraction to an English participle.
      // Row 1231: the total counts the backups left out at the start too, so "2 of 2" never hides two that were not imported.
      const head = esc(tf("{done} of {total} backups imported", {
        done: fmtNum(items.filter(i => i.state === "done").length, 0),
        total: fmtNum(items.length + (Array.isArray(st.left_out) ? st.left_out.length : 0), 0) }));
      // COMMITTED vs STAGED, at any moment (the checkpoint-interval ask). Rendered
      // ONLY when something is actually staged: at K = 1 there never is, so this
      // says nothing rather than printing a 0 that would read as a finding about
      // the import. The sentence names what a Stop would cost, because that is the
      // one thing the number alone does not say.
      const cp = st.checkpoint || {};
      //
      // PLAIN BLOCK TEXT, never the toast class (2026-09-26, I9, R2). These lines were
      // inline `<span class="note">` -- the TOAST style: 11 px padding, a shadow and a
      // slide-in animation -- so the box overlapped the header line above it, and because
      // the header carried the elapsed seconds the whole note was rewritten every tick and
      // the animation replayed once a second. The blinking R2 names, by construction.
      const stagedLine = (st.items_staged > 0)
        ? `<div class="card-caveat">${esc(tf(
            "Merged, not yet saved: {n} — written to your corpus at the next checkpoint, one every {k} backups.",
            { n: fmtNum(Number(st.items_staged), 0), k: cp.k || 1 }
          ))}</div>`
        : "";
      // THE TAIL PHASE HAS TO HAVE A HOME (field report 2026-08-11). A run does not end
      // when its last item does: _tune_after_run then merges the search index, inside the
      // same exclusive window, for minutes on a large corpus. The per-item live block
      // below only renders inside a row whose item is `running`, so with every item
      // "Done" that phase had nowhere to appear -- the header read "1/1 imported", the
      // item read "Done", collection was still paused and one core sat at 100%. The
      // backend was already publishing it; there was simply no element to put it in.
      // R827 R7(a) / R830: the whole-file check a scoped checkpoint left owed. A failed or unfinished check is said
      // in plain words and the run is never called complete; a failure names the safety copy kept before the run.
      const cc = st.corpus_check || null;
      let corpusCheckLine = "";
      if (cc && cc.state === "failed") {
        // The file name is isolated (<bdi translate="no">) so a right-to-left line cannot reorder it and no translator rewrites it.
        corpusCheckLine = `<div class="card-caveat">${cc.safety_net
          ? esc(tf("The check of your whole corpus after this import found a problem, so the import is not complete. The safety copy of your corpus from before the import is kept in your data folder as {name}.", { name: "\u0001name\u0002" }))
            .replace("\u0001name\u0002", () => `<bdi translate="no" dir="ltr">${esc(String(cc.safety_net))}</bdi>`)
          : esc(t("The check of your whole corpus after this import found a problem, so the import is not complete."))}</div>`;
      } else if (cc && cc.state === "unchecked") {
        corpusCheckLine = `<div class="card-caveat">${esc(t("The check of your whole corpus after this import did not finish, so the import is not complete. It runs again the next time the app starts."))}</div>`;
      }
      // R833 (row 426): the run's own safety copy, removed when no backup reached its swap and your corpus was confirmed
      // unchanged, or kept with the reason; then every safety copy left in the data folder, by count and total size.
      const sc = st.safety_copies || null;
      let safetyLine = "";
      if (sc && st.state !== "running") {
        const own = sc.safety_copy || null;
        const left = sc.leftovers || {};
        const bits = [];
        if (own && own.message) bits.push(esc(t(String(own.message))));
        if (typeof left.count === "number" && left.count > 0) {
          bits.push(esc(tf("Safety copies in your data folder: {n} ({size}). You can delete them by hand once you no longer need them.",
            { n: fmtNum(left.count, 0), size: humanBytes(left.bytes || 0) })));
          // R835: the folder, on screen only, isolated so a right-to-left line cannot reorder it, and selectable to copy.
          if (sc.folder) bits.push(`<bdi translate="no" dir="ltr" style="user-select:all">${esc(String(sc.folder))}</bdi>`);
        }
        if (bits.length) {
          safetyLine = `<div class="hint" title="${esc(t("A safety copy is a full copy of your corpus taken before an import changes anything. A copy whose import was refused before any change is removed. The others stay: a later import keeps the three newest, copies older than a week are removed by default, and you can delete any of them by hand from this folder once you no longer need them."))}">${bits.join(" · ")}</div>`;
        }
      }
      const tail = items.some((i) => i.state === "running") ? "" : _uxImPhaseBits(st.live, t);
      const tailLine = (st.state === "running" && tail) ? `<div>${tail}</div>` : "";
      // The RUN's bar counts STAGES, not items: with every item done the item count is
      // 100% while the search-index merge still holds the machine, and a full bar beside
      // a run that has not finished is exactly the claim this reports wrongly. `stages_*`
      // is absent on an older server, and then there is simply no bar — never a fallback
      // to the item count, which is the number being corrected.
      const runBar = document.getElementById("ux-imp-bar");
      if (runBar) {
        if (st.state === "running" && st.stages_total) {
          runBar.max = st.steps_total || st.stages_total;
          runBar.value = Math.min((st.steps_total ? st.steps_done : st.stages_done) || 0, runBar.max);
          runBar.style.display = "";
        } else {
          runBar.style.display = "none";
        }
      }
      // TWO PARTS, patched apart (I9): the header carries the elapsed seconds and changes
      // every tick; everything under it changes only when the run's facts do, and is not
      // touched in between.
      const headHtml = `<b>${head}</b>${st.elapsed_s != null ? ` · ${esc(_uxImDur(st.elapsed_s))}` : ""}`;
      // What the pause is and is not (R360). The visible lines carry the caveat (informed consent:
      // never behind a toggle); the hover carries the long form. A restore that copied the library
      // with a collection pass still running (collection_exit_unconfirmed) does NOT claim a pause: it
      // says it could not confirm one, and keeps saying so after the run (the loss outlives it). The
      // server answers that from the moment the wait gives up, not from the item's summary (which
      // does not exist until the swap), so the line is there during the copy, when the loss happens.
      // A run whose pause could not be established at all (collection_window_failed) says that, with
      // the same caveat, instead of staying silent where the risk is largest.
      const collLines = [];
      const running = st.state === "running";
      // The wait for a pass that was still running when the pause was asked for: up to ten minutes in
      // which the stage does not move. Said while it happens, with the time spent (a number from the
      // server's own clock on the wait, never an estimate of the time left). While it runs the
      // dialog does NOT say the pause is in place: the pass being waited for may never have been
      // asked to stop, and the server's own wait names it as running.
      const exitWait = running ? st.collection_exit_wait : null;
      const otherWork = running ? " " + t("Other background work is not paused: what it, or you, saves to your corpus while the import runs can be lost.") : "";
      let otherSaid = false;
      if (st.collection_exit_unconfirmed) {
        collLines.push(t("It could not be confirmed that background collection had stopped when the import copied your corpus, so what collection saved after that copy is not kept.") + otherWork);
        otherSaid = running;
      } else if (running && st.collection_window_failed) {
        collLines.push(t("Background collection could not be paused for this import, and other background work is not paused either: what they, or you, save to your corpus while the import runs can be lost."));
        otherSaid = true;
      } else if (running && st.collection_paused && !exitWait) {
        collLines.push(t("Background collection is paused for this whole import and resumes when it finishes.") + otherWork);
        otherSaid = true;
      }
      if (exitWait) {
        collLines.push(t("Waiting for background collection to finish what it is writing before your corpus is copied (up to 10 minutes).")
          + (exitWait.elapsed_s != null ? ` · ${_uxImDur(exitWait.elapsed_s)}` : "")
          + (otherSaid ? "" : otherWork));
      }
      const collHover = esc(t("Paused: the collection loop, the Collect now button, the saving of Wikipedia updates, and the index and count builds and the AI language detection the app starts by itself (the builds start again after the import, the language detection with the next collection pass). Not paused: the background tasks (markets, calendars, law, hazards, crawling and backfill), background jobs you started (the import first waits for them to finish), AI sweeps you start, start-up upkeep and anything you change in the app. Wikipedia changes that arrive during the import wait in a limited buffer and are saved after it; on a long import the oldest are dropped and the gap is recorded. Some background jobs wait at their next batch and carry on after the import, so a batch that is already running can still save to your corpus. Starting collection again yourself while the import runs (the Collection switch, the Start button, or switching the network back on) is not blocked. The import merges the backup into a copy of your corpus and then replaces your corpus with that copy. Whatever is saved to your corpus after the copy was made and before it is replaced is not in the copy, except your settings, agenda and interface choices, which are carried over. Before it makes each copy, the import waits up to 10 minutes for a collection pass that was still running; if one is still running after that, the import goes on and says so."));
      const collHtml = collLines.map((line) => `<div title="${collHover}">${esc(line)}</div>`).join("");
      // Row 823: the swap's wait for another job that is still writing (row 819: it can last hours, and the stage alone
      // says only "swap"). Said while the server's own heartbeat says it waits, with the time since the swap began.
      const swapWait = running ? st.swap_wait : null;
      const swapWaitLine = swapWait
        ? `<div>${esc(t("Waiting for another job to finish writing before the import is put in place. You can stop the import at any time.")
          + (swapWait.elapsed_s != null ? ` · ${_uxImDur(swapWait.elapsed_s)}` : ""))}${
          // Row 833 (wording approved 2026-12-09): what it waits for, as job labels the app already shows and translates
          // (the server sends locale keys, never a raw thread or lease name); with no label, the sentence above alone.
          Array.isArray(swapWait.holder_labels) && swapWait.holder_labels.length
            ? ` ${esc(tf("It is waiting for: {holder}.", { holder: swapWait.holder_labels.map((l) => t(String(l))).join(", ") }))}`
            : ""}</div>`
        : "";
      // Row 1678: another program has the library open. The run goes on and can only be put in place once that program is closed, so it
      // is said from the start (the server looks again every few seconds; at the end the line above says the wait itself).
      const elsewhereLine = running && st.library_open_elsewhere
        ? `<div>${esc(t("Another program has your library open (for example a second Open Omniscience on the same data folder). The import goes on, but at its end it waits until that program is closed. What that program saves to your library meanwhile can be lost. You can stop the import at any time."))}</div>`
        : "";
      // Row 1110: the run waits for other work to finish before an import (work the person started, an export, a rebuild, or a
      // job of the app's own that has not reached a safe point yet) and goes on by itself when it ends. Said while the server's own
      // heartbeat says it waits, with the time waited and the jobs' labels (each translated where the page has it).
      const writerWait = running ? st.writer_wait : null;
      const writerWaitLine = writerWait
        ? `<div>${esc(t("Waiting for other work to finish before importing. The import starts by itself when that work ends; you can stop the import at any time.")
          + (writerWait.elapsed_s != null ? ` · ${_uxImDur(writerWait.elapsed_s)}` : ""))}${
          Array.isArray(writerWait.labels) && writerWait.labels.length
            ? ` ${esc(tf("It is waiting for: {holder}.", { holder: writerWait.labels.map((l) => t(String(l))).join(", ") }))}`
            : ""}</div>`
        : "";
      const bodyHtml = _uxImLeftOutHtml(st, t, tf)
        + stagedLine
        + corpusCheckLine
        + safetyLine
        + tailLine
        + collHtml
        + elsewhereLine
        + writerWaitLine
        + swapWaitLine
        + (st.state === "interrupted" ? _uxImInterruptedHtml(t) + (typeof _uxImLandingUnknownRunHtml === "function" ? _uxImLandingUnknownRunHtml(t, st) : "") : "");
      if (note) {
        _uxPatchRow(note, "head", headHtml, headHtml);
        _uxPatchRow(note, "body", bodyHtml, bodyHtml);
      }

      _uxImLastStatus = st;
      _uxImView = "run";
      _uxImRenderStages(st, _uxImRx, t, tf);
      _uxImRenderStatements(st, _uxImRx, t, tf);
      // Row 440: the run at a glance, the Detailed view's figures and the top-bar pill,
      // all from this same read. Guarded so a test that extracts this renderer alone
      // runs without them.
      if (typeof _uxImPaintView === "function") _uxImPaintView();
      if (typeof _uxImRenderHero === "function") _uxImRenderHero(st);
      if (typeof _uxImRenderFacts === "function") _uxImRenderFacts(st);
      if (typeof _ooImportPillPaint === "function") _ooImportPillPaint(st);

      for (const it of items) {
        // ISOLATED (2026-09-26, I12): a folder name is Latin text with a leading digit run,
        // and in an RTL page an un-isolated one is reordered around its neighbours --
        // "202609261808_OpenOmniscience_Backup_2" drew as "OpenOmniscience_Backup_2 — Done ·
        // 4s_202609261808". <bdi> keeps it one unit in either direction.
        const label = `<bdi>${esc(it.label || it.kind)}</bdi>`;
        const state = esc(t(_UX_IM_STATE_LABEL[it.state] || it.state));
        const el = it.elapsed_s != null ? ` · ${esc(_uxImDur(it.elapsed_s))}` : "";
        // The item's error as the dialog's inline text (Y2), not the toast `.note` box --
        // a floating notification's padding, shadow and slide-in inside a list of rows.
        // A backup stopped mid-merge keeps the interruption's text on the item for the
        // diagnostics, but it is not a failure and is not drawn as one (R68).
        const err = (it.error && it.state !== "stopped")
          ? `<div class="hint" style="color:var(--err);margin:2px 0 0;margin-inline-start:14px;overflow-wrap:anywhere">${esc(ooServerText(it.error))}</div>`
          : "";
        // Row 498 (R861 c): an item its own job row paused or stopped part way says so ON ITS ROW, with what to do next, and the
        // Simple view keeps it (it is the one row that needs a click).
        // Row 832: an item a restart left undecided says so on its own row (it has no error to show).
        const unknownLine = (typeof _uxImLandingUnknownLine === "function") ? _uxImLandingUnknownLine(it, t) : "";
        const landing = unknownLine
          ? `<div class="hint" style="color:var(--warn);margin:2px 0 0;margin-inline-start:14px;overflow-wrap:anywhere">${esc(unknownLine)}</div>`
          : "";
        // Row 859: a newsletters or large-data item the app stopped under says what to do next (it has no error to show either).
        const againLine = (!unknownLine && typeof _uxImAgainSafeLine === "function") ? _uxImAgainSafeLine(it, t) : "";
        const again = againLine
          ? `<div class="hint" style="color:var(--warn);margin:2px 0 0;margin-inline-start:14px;overflow-wrap:anywhere">${esc(againLine)}</div>`
          : "";
        const partWay = (it.state === "stopped" && it.summary && it.summary.paused_part_way)
          ? `<div class="hint" style="color:var(--warn);margin:2px 0 0;margin-inline-start:14px;overflow-wrap:anywhere">${esc(_uxPartWayLines(it.summary, t, _uxImHasLater(items, it)).join(" "))}</div>`
          : "";
        const live = it.state === "running" ? _uxImLive(st.live, t) : "";
        const dot = {
          done: "var(--ok)", error: "var(--err)", running: "var(--accent)",
          // Not the OK green: a staged item is real progress that is not yet safe,
          // and painting it as done would say the opposite of its own label.
          staged: "var(--warn)", discarded: "var(--err)",
        }[it.state] || "var(--muted)";
        // Which of the four stages THIS item is in. Absent for a kind that does not
        // walk them (a large-data copy, a newsletter import): the backend says which
        // is which with `stage_applicable`, so an empty cell is never a failed read.
        //
        // ONLY WHILE IT IS ON ITS WAY (2026-09-26, I14). The stage is a high-water mark, so a
        // FINISHED backup kept "stage 2 of 4" -- the last stage it walked itself, stages 3
        // and 4 belonging to the run -- and a row reading "Done · stage 2 of 4" says both
        // "finished" and "half-way". A running item is in that stage; a staged one waits
        // in it for the checkpoint; any other state has left the per-item stages behind.
        const stg = (it.stage_applicable && it.stage && (it.state === "running" || it.state === "staged"))
          ? ` <span class="muted">· ${esc(tf("stage {n} of {total}", { n: it.stage, total: 4 }))}</span>`
          : "";
        // overflow-wrap (I13): at 375 px an unbroken folder name ran 46 px past the dialog.
        // The NAME breaks anywhere (it is a folder name, not prose), so it starts beside
        // its dot instead of leaving the dot alone on a line; the words after it still
        // break only at spaces.
        // margin-inline-END (2026-09-27 re-walk, I-4): a physical margin-right sat on the
        // dot's OUTER side in RTL, and the label touched it.
        // Row 440: the Simple view keeps every row that carries a warning (a failure, an
        // error text, a merge not yet saved) and folds the ones that are going fine.
        const alertRow = !!(err || partWay || it.state === "staged" || it.state === "error" || it.state === "cancelled"
          || it.state === "discarded" || it.state === "interrupted");
        const html = `<div class="imp-row${alertRow ? " imp-row-alert" : ""}" style="overflow-wrap:anywhere"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${dot};margin-inline-end:6px"></span>`
          + `<b style="word-break:break-all">${label}</b> <span class="muted">— ${state}${el}</span>${stg}${live}</div>${err}${partWay}${landing}${again}`;
        _uxPatchRow(rows, String(it.id || it.label || it.kind), html, html);
      }
      _uxPruneRows(rows, items.map((it) => String(it.id || it.label || it.kind)));
    }

    // Q202 = a: four rows with their own progress. `rx` is the re-index job's own
    // status (stage 4 outlives the run, so the queue cannot speak for it) or null when
    // it could not be read -- which the row SAYS, rather than showing a zero.
    // `only` ("reindex") draws stage 4 alone: the fresh page a reopen shows while the
    // re-index of a finished run is still draining (_uxImFreshView).
    // Did the run END having brought nothing into the corpus? Pure. Every restore failed,
    // was cancelled or discarded -- none is done, and none was skipped as already there.
    // Stages 3 and 4 then have nothing of this import's to work on, and their own words
    // ("done", "complete") would claim otherwise beside two red "Failed" rows (2026-09-28
    // walk: a wrong passphrase read "Merge the search index -- done" and "Re-index the
    // imported articles -- complete").
    // Row 837: a restore whose outcome is unknown may have been saved (its swap may have landed before the app stopped),
    // so "nothing was imported" is not known: such a run is not "nothing merged", and stage 4 says what its own job and
    // the measured backlog say, as it does after a run that imported something.
    function _uxImNothingMerged(st) {
      if (!st || !_UX_IM_RUN_ENDED[st.state]) return false;
      const restores = (st.items || []).filter((i) => i.kind === "corpus" || i.kind === "legacy");
      const mayHaveMerged = (i) => i.state === "done" || i.state === "skipped" || _uxImOutcomeUnknown(i);
      return restores.length > 0 && !restores.some(mayHaveMerged);
    }

    function _uxImRenderStages(st, rx, t, tf, only) {
      const host = document.getElementById("ux-imp-stages");
      if (!host) return;
      const stages = (st.stages || []).filter((r) => !only || String(r.key || r.n) === only);
      if (!stages.length) { host.innerHTML = ""; return; }   // older server: no claim
      const none = _uxImNothingMerged(st);
      for (const sRow of stages) {
        const key = String(sRow.key || sRow.n);
        const title = esc(t(_UX_IM_STAGE_LABEL[key] || key));
        // A run that ENDED is not pending, and grey-like-pending is how the backend's
        // own distinction became invisible. Deliberate endings (the operator stopped or
        // cancelled) are warned, not errored; an interrupt or a failure is an error.
        // Stage 4's dot reads the SAME status its text does (2026-09-27 re-walk, I-7): the
        // queue reports that row as "external" by design -- it does not own the re-index
        // -- so a dot keyed on the row's state stayed not-started grey through the whole
        // drain and after it, beside a line counting up to "complete".
        const idle = none && (key === "reindex"
          ? !(rx && (rx.state === "running" || rx.state === "paused"))
            && !(rx && rx.backlog && Number(rx.backlog.articles_pending) > 0)
          : key === "search_index" && sRow.state === "done");
        const dot = idle ? "var(--muted)" : key === "reindex" ? _uxImReindexDot(rx, st) : ({
                      done: "var(--ok)", running: "var(--accent)", pending: "var(--muted)",
                      external: "var(--muted)", stopped: "var(--warn)",
                      cancelled: "var(--warn)", interrupted: "var(--err)",
                      error: "var(--err)" }[sRow.state] || "var(--muted)");
        const bits = [];
        // The error words are COLOURED TEXT, never the toast `.note` box: an inline toast
        // (11 px padding, a shadow, a slide-in) inside a row overlaps the rows above and
        // below it -- the overlap R2 calls a defect (I9).
        if (idle) {
          bits.push(esc(t("nothing to do — no backup was imported")));
        } else if (key === "reindex") {
          bits.push(_uxImReindexBits(rx, t, tf, st));
        } else if (sRow.measured && sRow.total) {
          bits.push(esc(tf("{done} of {total} backups", { done: sRow.done || 0, total: sRow.total })));
          if (sRow.failed) bits.push(`<span style="color:var(--err)">${esc(tf("{n} failed", { n: sRow.failed }))}</span>`);
          // Row 837: the backups whose outcome is unknown, counted apart by the server (never under "failed").
          if (sRow.unknown) {
            const why = (typeof _uxImUnknownHover === "function") ? _uxImUnknownHover(t) : "";
            bits.push(`<span style="color:var(--warn)"${why ? ` title="${esc(why)}"` : ""}>${esc(ooLabelText(t("Unknown"), fmtNum(sRow.unknown, 0)))}</span>`);
          }
        } else if (sRow.state === "done") {
          bits.push(esc(t("done")));
        } else if (sRow.state === "running") {
          // No number, and the reason is stated rather than a bar drawn over nothing.
          bits.push(esc(t("running")));
        } else if (sRow.skipped) {
          bits.push(esc(t("skipped — the import was stopped")));
        } else if (!_UX_IM_ENDED[sRow.state]) {
          // "not started" is a claim about the FUTURE; on an ended row the ending below
          // is the whole truth (a stage the process died in HAD started).
          bits.push(esc(t("not started")));
        }
        // ...and it SAYS which ending it was, reusing _UX_IM_STATE_LABEL -- the same four
        // words the item rows already use, already translated. A row that reads "2 of 4
        // backups" with nothing else cannot distinguish "two still to come" from "the app
        // died after two", which is the whole point of the backend carrying the ending.
        if (_UX_IM_ENDED[sRow.state]) {
          bits.push(`<span style="color:var(--err)">${esc(t(_UX_IM_STATE_LABEL[sRow.state] || sRow.state))}</span>`);
        }
        if (sRow.phase) {
          bits.push(`<span class="muted">${esc(_uxVolPhase(sRow.phase, "restore", t))}</span>`);
        }
        const link = key === "reindex"
          ? ` <a href="#" data-on-click="ooPrevent(event);openTaskManager()">${esc(t("open the task manager"))}</a>`
          : "";
        const html = `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${dot};margin-inline-end:6px"></span>`
          + `<b>${sRow.n}. ${title}</b> <span class="muted">— ${bits.filter(Boolean).join(" · ")}</span>${link}`;
        _uxPatchRow(host, key, html, html);
      }
      _uxPruneRows(host, stages.map((r) => String(r.key || r.n)));
    }

    // Stage 4's own line, as a PURE function of the re-index job's status. THREE
    // states, kept apart on purpose: unread (we could not ask), idle-with-a-backlog
    // (work is owed and nothing is draining it), and running (a measured count). A
    // `0` for any of the first two would claim the re-index is finished.
    //
    // `st`, the run, decides what an EMPTY backlog means (2026-09-26, I2). A run still
    // in flight has not reached stage 4 -- nothing it carries has been merged yet, or
    // its re-index is deferred to the run's end -- so an empty backlog then is "not
    // started", and "complete" at 0 of 4 imported claimed a stage nobody had begun.
    function _uxImReindexBits(rx, t, tf, st) {
      if (!rx) return `<span class="muted">${esc(t("could not be read"))}</span>`;
      const bk = rx.backlog || null;
      if (bk && bk.available === false) {
        return `<span class="muted">${esc(t("the backlog could not be read"))}</span>`;
      }
      const left = bk ? bk.articles_pending : null;
      if (rx.state === "running") {
        const done = rx.done || 0, total = rx.total || 0;
        // Through fmtNum (Y3), the app's one ruled number writer: raw, "1200 of 4800"
        // sat beside "3,600 articles left" one line over, and grouped no thousands at all.
        return total
          ? esc(tf("resuming re-index — {done} of {total} articles", { done: fmtNum(done, 0), total: fmtNum(total, 0) }))
          : esc(t("resuming re-index"));
      }
      if (left != null && left > 0) {
        return esc(tf("{n} articles left to re-index", { n: fmtNum(Number(left), 0) }));
      }
      if (left === 0) return (st && st.state === "running") ? esc(t("not started")) : esc(t("complete"));
      return `<span class="muted">${esc(t("not measured"))}</span>`;
    }

    // Stage 4's DOT, branch for branch the states _uxImReindexBits words, so the colour
    // can never say something the line beside it does not (I-7): running is the accent,
    // work owed with nothing draining it is a warning, a measured empty backlog after the
    // run is done, and everything unread, unmeasured or not yet started stays grey.
    function _uxImReindexDot(rx, st) {
      if (!rx) return "var(--muted)";
      const bk = rx.backlog || null;
      if (bk && bk.available === false) return "var(--muted)";
      if (rx.state === "running") return "var(--accent)";
      const left = bk ? bk.articles_pending : null;
      if (left != null && left > 0) return "var(--warn)";
      if (left === 0) return (st && st.state === "running") ? "var(--muted)" : "var(--ok)";
      return "var(--muted)";
    }

    // Q203 = a: the three statements, each keyed on ITEM STATE (unambiguous) rather
    // than on a live phase (which straddles). A pure function of the two payloads, so
    // what it SAYS is testable, not merely that the identifiers appear in the source.
    function _uxImStatements(st, rx, t, tf) {
      // EVERY ITEM IN THE RUN, not only the restore kinds. The first version filtered to
      // corpus/legacy, so the moment a (fast) corpus restore finished it announced "the
      // import files can be removed" and "safe to close" while a `blobs` item from the
      // SAME click -- wiki dumps, maps, models, gigabytes -- was still copying out of
      // that same folder. `_uxImScan` pre-checks every box, so a mixed run is the normal
      // case, not a corner. An operator acting on that sentence deletes the source of a
      // transfer still reading it. The statement is unscoped in plain words ("the import
      // files", "everything they carried"), so its test has to be unscoped too.
      //
      // And SUCCEEDED, not merely finished: a failed blobs item means the folder still
      // holds something that never arrived, so "everything they carried is in your
      // corpus" would be false in the other direction.
      const done = (i) => i.state === "done" || i.state === "skipped";
      const items = st.items || [];
      const restores = items.filter((i) => i.kind === "corpus" || i.kind === "legacy");
      // BOTH halves, and each is load-bearing on its own. The restores decide whether
      // there is a corpus claim to make at all (a blobs-only run carries nothing INTO
      // the corpus, so it may never say "everything they carried is in your corpus");
      // the whole run decides whether the folder is finished with (see above).
      const saved = restores.length > 0 && restores.every(done) && items.every(done);
      const out = [];
      // A RUN THAT HAS ENDED WITHOUT SAVING EVERYTHING (2026-09-28 walk). "Keep the import
      // files until this import is saved" and "Closing the app now abandons whatever has
      // not been saved yet" are about a run in flight; after a wrong passphrase they sat
      // under two failed backups for good, promising a save that will never come -- and
      // "Analytics are complete -- every imported article is indexed" was vacuously true
      // of an import that brought in nothing. Once the run is over, say what it left.
      if (_UX_IM_RUN_ENDED[st.state] && restores.length > 0 && !saved) {
        // Row 837: an item whose outcome is unknown may be in your corpus. The run then never says that nothing reached
        // the corpus, nor that its backups have to be imported again: the app does not know either. The advice to keep
        // the files stays, in the words that claim neither (the item's own row and the run's line carry the row-832
        // sentence, and a failed item its error); with a backup known saved, the two statements that hold whatever the
        // unknown item did follow it. Two lines stand before the analytics ones, as everywhere (_uxImRenderStatements).
        if (items.some(_uxImOutcomeUnknown)) {
          out.push({ ok: false, text: t("Keep the import files to import them again.") });
          if (!restores.some(done)) return out;
          out.push({ ok: true, text: t("Safe to close or update the app — the re-index picks up where it left off on the next start.") });
          out.push(..._uxImAnalyticsStatement(st, rx, t, tf));
          return out;
        }
        if (!restores.some(done)) {
          // Row 856: no backup reached the corpus, but a newsletters item of the same run may have: it commits as it goes
          // (import_job: a chunk at a time), so one that stored something, or that was killed or failed part way with no
          // count held (row 844), leaves "exactly as it was before" false or unknown. The sentence is then left out and
          // nothing is claimed in its place; the advice to keep the files stands. A large-data copy (`blobs`) places
          // files beside the corpus and never writes it, so it is not read here.
          const stored = (i) => Number(i.summary && i.summary.tally && i.summary.tally.stored) > 0;
          // Stopped with no summary: Stop was pressed while a chunk raised, and the chunks before it were committed.
          const mayHaveStored = (i) => i.kind === "newsletters"
            && (stored(i) || i.state === "interrupted" || i.state === "error" || (i.state === "stopped" && !i.summary));
          if (!items.some(mayHaveStored)) {
            out.push({ ok: false, text: t("Nothing from this import reached your corpus — it is exactly as it was before.") });
          }
          // A Stop has no cause to fix: it was the operator's own choice.
          out.push({ ok: false, text: st.state === "stopped"
            ? t("Keep the import files to import them again.")
            : t("Keep the import files: once the cause is fixed, import them again.") });
          return out;
        }
        out.push({ ok: false, text: t("Keep the import files of the backups that did not finish — they have to be imported again.") });
        out.push({ ok: true, text: t("Safe to close or update the app — the re-index picks up where it left off on the next start.") });
        out.push(..._uxImAnalyticsStatement(st, rx, t, tf));
        return out;
      }
      out.push(saved
        ? { ok: true, text: t("The import files can be removed — everything they carried is in your corpus now.") }
        : { ok: false, text: t("Keep the import files until this import is saved — nothing is durable until then.") });
      out.push(saved
        ? { ok: true, text: t("Safe to close or update the app — the re-index picks up where it left off on the next start.") }
        : { ok: false, text: t("Closing the app now abandons whatever has not been saved yet; your corpus is untouched.") });
      out.push(..._uxImAnalyticsStatement(st, rx, t, tf));
      return out;
    }

    // The third statement, about stage 4, on its own: an ended run that saved part of its
    // backups carries it too, beside its own first two.
    function _uxImAnalyticsStatement(st, rx, t, tf) {
      const bk = rx && rx.backlog;
      if (!rx || !bk || bk.available === false) {
        return [{ ok: false, text: t("Whether analytics have caught up could not be read.") }];
      }
      if ((bk.articles_pending || 0) > 0) {
        return [{ ok: false, text: tf(
          "Analytics are still catching up: {n} imported article(s) carry no keywords until the re-index finishes.",
          { n: fmtNum(Number(bk.articles_pending), 0) }) }].concat(_uxImStageLines(bk, tf));
      }
      if (st.state === "running" || rx.state === "running") {
        // AFTER STAGE 4, and not before (Q203 = a; 2026-09-26, I2). An empty backlog at
        // the START of a run is a fact about the corpus BEFORE this import -- nothing it
        // carries has been merged, let alone re-indexed -- and the check mark read
        // "Analytics are complete" at 0 of 4 imported. While the run (stages 1-3) or the
        // drain (stage 4) is still going, the statement says what it is waiting for.
        return [{ ok: false, text: t("Analytics are complete once the re-index (stage 4) finishes.") }];
      }
      return [{ ok: true, text: t("Analytics are complete — every imported article is indexed.") }];
    }

    // R824 (row 405): per stage, the imported articles whose extraction was reused from the
    // backup, done on this computer, and still to do (and the stamps too old to say) -- counts read from the stamps,
    // never estimated. A stage the backlog did not report is left out, never drawn as zeros.
    function _uxImStageLines(bk, tf) {
      const st = bk && bk.stages;
      if (!st) return [];
      const out = [];
      for (const [key, tpl] of [
        ["kw", "Keywords and dates, articles reused from the backup: {carried}; extracted on this computer: {here}; still to extract: {awaiting}."],
        ["www", "Places, people and organisations, articles reused from the backup: {carried}; extracted on this computer: {here}; still to extract: {awaiting}."],
      ]) {
        const s = st[key];
        if (!s) continue;
        out.push({ ok: Number(s.awaiting) === 0, text: tf(tpl, {
          carried: fmtNum(Number(s.carried), 0), here: fmtNum(Number(s.extracted_here), 0),
          awaiting: fmtNum(Number(s.awaiting), 0) }) });
        // A stamp written before stamps recorded where they came from: carried or extracted here, nobody can say which now.
        if (Number(s.not_recorded) > 0) {
          out.push({ ok: true, text: tf("{n} more articles were extracted before this version began recording whether an extraction came from a backup, so for these it is not known.", {
            n: fmtNum(Number(s.not_recorded), 0) }) });
        }
      }
      return out;
    }

    // Row 553 (R880 point 4 as ruled): the run's FIRST statements when part of its stage-4
    // work is owed to a change in text-analysis libraries -- said before stage 4, not after.
    // Two sources. (B) A backup whose articles were analysed with other libraries: the merge
    // reads it from the backup's own engine records, so it exists once that item has merged,
    // which is before stage 4 starts (the drain waits for the run). (Boot) Carried articles of
    // an import still pending whose libraries changed on this computer since: boot reads it
    // before it asks for the drain (rx.library_change). Library NAMES only from a backup (its
    // versions are its own text, never copied); versions only from this machine's records.
    // Pure: a function of the two payloads, so tests/library_change_node_test.js runs it.
    function _uxImLibraryLines(st, rx, t, tf) {
      const out = [];
      let n = 0;
      let unread = false;
      const names = new Set();
      for (const it of (st && st.items) || []) {
        const s = it && it.summary;
        const rep = s && typeof s === "object" ? (s.report || s) : null;
        const carry = rep && rep.plan && rep.plan._derived_carry;
        const lib = carry && carry.differences && carry.differences.libraries;
        if (lib && Number(lib.articles) > 0) {
          n += Number(lib.articles);
          if (Number(lib.unread) > 0) unread = true;   // some of the backup's engines could not be read: n is not the count
          for (const x of lib.names || []) names.add(String(x));
        }
      }
      // Row 1085: articles a sample let the import keep are not analysed again, so they are not in this line's count.
      let kept = 0;
      for (const it of (st && st.items) || []) {
        const s = it && it.summary;
        const rep = s && typeof s === "object" ? (s.report || s) : null;
        const carry = rep && rep.plan && rep.plan._derived_carry;
        kept += Number(carry && (carry.carried || {}).sample_marked) || 0;
      }
      if (!unread) n = Math.max(0, n - kept);   // when the count could not be read, n is a lower bound: leave it as it is
      if (n > 0 && unread) {
        out.push({ ok: false, text: tf(
          "Articles in this backup were analysed with other text-analysis libraries ({libs}); their number could not be read. Those new to your corpus are analysed again here in stage 4. Keyword views can be slower until it finishes.",
          { libs: [...names].sort().join(", ") }) });
      } else if (n > 0) {
        out.push({ ok: false, text: tf(
          "{n} articles in this backup were analysed with other text-analysis libraries ({libs}); those new to your corpus are analysed again here in stage 4. Keyword views can be slower until it finishes.",
          { n: fmtNum(n, 0), libs: [...names].sort().join(", ") }) });
      }
      // Row 1085 (R1041): what the sample-checked carry kept, and the language groups whose sample differed.
      let marked = 0, differed = 0;
      for (const it of (st && st.items) || []) {
        const s = it && it.summary;
        const rep = s && typeof s === "object" ? (s.report || s) : null;
        const carry = rep && rep.plan && rep.plan._derived_carry;
        const sc = carry && carry.sample_check;
        if (!sc) continue;
        marked += Number((carry.carried || {}).sample_marked) || 0;
        differed += (sc.groups || []).filter((g) => g && !g.passed).length;
      }
      if (marked > 0) {
        out.push({ ok: false, text: tf(
          "{n} articles: analysis kept from another version because a sample of their language matched here. You can confirm them in the background in Settings, Storage.",
          { n: fmtNum(marked, 0) }) });
      }
      if (differed > 0) {
        out.push({ ok: false, text: tf("In {n} language groups the sample differed, so those articles are analysed again here.", { n: fmtNum(differed, 0) }) });
      }
      const lc = rx && rx.library_change;
      if (lc && lc.changed) {
        const libs = ooLibraryChangeLibs(lc.libraries, t);
        out.push({ ok: false, text: lc.articles == null
          ? tf("The text-analysis libraries on this computer changed ({libs}) after part of a pending import was analysed, so the re-index analyses those articles again. Their number could not be read.", { libs })
          : tf("The text-analysis libraries on this computer changed ({libs}) after {n} imported articles were analysed, so the re-index analyses them again.", { libs, n: fmtNum(Number(lc.articles), 0) }) });
      }
      return out;
    }

    // `only` ("reindex") keeps the analytics statement alone -- the one of the three that
    // is about stage 4 -- for the fresh page a reopen shows (_uxImFreshView). The
    // library-change lines (row 553) go FIRST either way.
    function _uxImRenderStatements(st, rx, t, tf, only) {
      const host = document.getElementById("ux-imp-statements");
      if (!host) return;
      const all = _uxImStatements(st, rx, t, tf);
      const lines = _uxImLibraryLines(st, rx, t, tf).concat(only === "reindex" ? all.slice(2) : all);
      const html = lines.map((l) =>
        `<div><span aria-hidden="true">${l.ok ? "✓" : "•"}</span> ${esc(l.text)}</div>`
      ).join("");
      if (host.dataset.sig === html) return;
      host.dataset.sig = html;
      host.innerHTML = html;
    }

    // The current PHASE's own honest unit (ruling 14) -- never a made-up percentage of
    // the whole run, whose items are different kinds of work over different units.
    function _uxImPhaseBits(live, t) {
      // TWO SHAPES, one reader. A sub-job's mirrored status nests its phase under
      // `progress`; the run's own tail phase (_tune_after_run) is a flat dict with no
      // sub-job to mirror. Reading only the nested one silently dropped the tail phase
      // even where it WAS rendered -- a second, independent reason it was invisible.
      const p = (live && (live.progress || live)) || {};
      if (!p.phase) return "";
      const bits = [esc(_uxVolPhase(p.phase, "restore", t))];
      // Keyed frames with grouped numbers (R14): "2/1 200 articles" welded a raw
      // fraction to an English noun.
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      if (p.phase_index && p.phase_total) bits.push(esc(tf("phase {n} of {total}", { n: fmtNum(p.phase_index, 0), total: fmtNum(p.phase_total, 0) })));
      if (p.merge_steps) {
        bits.push(esc(p.merge_steps === 1 ? tf("{done} of {total} step", { done: fmtNum(p.merge_step || 0, 0), total: fmtNum(1, 0) })
          : tf("{done} of {total} steps", { done: fmtNum(p.merge_step || 0, 0), total: fmtNum(p.merge_steps, 0) })));
      }
      if (p.reindex_total) {
        bits.push(esc(p.reindex_total === 1 ? tf("{done} of {total} article", { done: fmtNum(p.reindex_done || 0, 0), total: fmtNum(1, 0) })
          : tf("{done} of {total} articles", { done: fmtNum(p.reindex_done || 0, 0), total: fmtNum(p.reindex_total, 0) })));
      }
      return bits.join(" · ");
    }

    function _uxImLive(live, t) {
      // The per-ITEM form: a trailing clause on that item's own row. The header wants
      // the same facts without the leading separator, so the bits are shared rather
      // than the string sliced.
      const bits = _uxImPhaseBits(live, t);
      return bits ? ` <span class="muted">· ${bits}</span>` : "";
    }

    // A queue row's elapsed time: the shared keyed duration frames, isolated and
    // unbreakable like the per-item duration (R14). "3m 5s" was English shorthand in
    // every locale, and "0s" had its unit read first beside Arabic text.
    function _uxImDur(s) {
      s = Math.max(0, Math.round(Number(s) || 0));
      const TF = _uxDurTf();
      if (s < 60) return _uxDurIso(TF("{n} s", { n: s }));
      const m = Math.floor(s / 60);
      if (m < 60) return _uxDurIso(TF("{m} min {s} s", { m, s: s % 60 }));
      return _uxDurIso(TF("{h} h {m} min", { h: Math.floor(m / 60), m: m % 60 }));
    }

    // ── THE RUN AT A GLANCE (row 440, 2026-11-25) ─────────────────────────────
    // The user asked for an import screen that is pleasant to watch, can be read
    // simply or in detail, and whose status and percentage show in the top bar. Every
    // figure below is one the server already publishes; nothing here is computed from
    // time or bytes the run did not measure.
    //
    // THE PERCENTAGE COUNTS IMPORT STEPS: a backup counts the steps inside it, any other
    // item one, and the search-index merge after the last item one more (`steps_done` /
    // `steps_total`, the same figure the task manager's import job shows; row 1663).
    // It is not a share of bytes or of time, so it can sit still through a long
    // backup and then move; the hover says so. An older server without the two
    // fields gets no percentage at all, never one taken from the item count.
    //
    // The current phase's OWN bar is drawn only when that phase publishes a counter
    // (merge steps, articles re-indexed). Otherwise it is indeterminate and says why.
    // The time left is said for the step under way only, where its speed is measured
    // (_uxImTimeLeftLines); none is computed for the run or for a whole backup.
    const _UX_IM_FAILED_STATES = { error: 1, cancelled: 1, discarded: 1, interrupted: 1 };
    // Row 837: an item whose outcome is unknown (rows 832, 836: the app stopped before the result was recorded, so its
    // save may or may not have landed; the two causes _uxImLandingUnknownLine reads) is counted apart, never as failed.
    // The server's stage rows count the same items the same way (import_queue.outcome_unknown).
    const _UX_IM_UNKNOWN_CAUSES = { "commit-not-recorded": 1, "app-stopped-before-commit-recorded": 1 };
    function _uxImOutcomeUnknown(it) {
      return !!(it && it.state === "interrupted" && typeof it.discarded_cause === "string"
        && Object.prototype.hasOwnProperty.call(_UX_IM_UNKNOWN_CAUSES, it.discarded_cause));
    }
    // The hover of an Unknown count: the approved row-832 sentence, unchanged, from its one place (it holds for both
    // causes, which is why they are counted together). "" for a harness that does not load that helper.
    function _uxImUnknownHover(t) {
      return (typeof _uxImLandingUnknownLine === "function")
        ? _uxImLandingUnknownLine({ state: "interrupted", discarded_cause: "commit-not-recorded" }, t) : "";
    }

    // Pure: the run's measured facts, in the shape the hero and the top-bar pill draw.
    function _uxImRunModel(st) {
      const items = (st && st.items) || [];
      // Row 1231: the backups the run left out at its start (their passphrase does not open them) are not items, so they are
      // counted from `left_out`: a run that left any out never reads as a clean finish.
      const leftOut = Array.isArray(st && st.left_out) ? st.left_out.length : 0;
      const tally = { done: 0, skipped: 0, running: 0, waiting: 0, failed: 0, unknown: 0, staged: 0, stopped: 0, leftOut };
      for (const it of items) {
        // Apart, as the item rows and the run header count them: "Done" is a backup this
        // import wrote, "Skipped" one that was already in your corpus.
        if (it.state === "done") tally.done++;
        else if (it.state === "skipped") tally.skipped++;
        else if (it.state === "running") tally.running++;
        else if (it.state === "queued") tally.waiting++;
        else if (it.state === "staged") tally.staged++;
        else if (it.state === "stopped") tally.stopped++;
        else if (_uxImOutcomeUnknown(it)) tally.unknown++;
        else if (_UX_IM_FAILED_STATES[it.state]) tally.failed++;
      }
      // Row 1663: the steps INSIDE a backup, where the server counts them; an older server counts whole items only.
      const fine = !!(st && st.steps_total);
      const sd = Number(st && (fine ? st.steps_done : st.stages_done)), stt = Number(st && (fine ? st.steps_total : st.stages_total));
      const counted = isFinite(sd) && isFinite(stt) && stt > 0;
      const pct = counted ? Math.max(0, Math.min(100, Math.floor(100 * Math.min(sd, stt) / stt))) : null;
      const curIdx = (st && Number.isInteger(st.cursor)) ? st.cursor : -1;
      const cur = (curIdx >= 0 && curIdx < items.length) ? items[curIdx] : null;
      const p = (st && st.live && (st.live.progress || st.live)) || {};
      let phaseFrac = null;
      if (p.merge_steps) phaseFrac = Math.min(1, (p.merge_step || 0) / p.merge_steps);
      else if (p.reindex_total) phaseFrac = Math.min(1, (p.reindex_done || 0) / p.reindex_total);
      return {
        state: (st && st.state) || "",
        running: !!(st && st.state === "running"),
        pct, stepsDone: counted ? Math.min(sd, stt) : null, stepsTotal: counted ? stt : null,
        tally, total: items.length,
        current: (cur && cur.state === "running") ? cur : null,
        currentN: (cur && cur.state === "running" && curIdx >= 0) ? curIdx + 1 : null,
        phase: p.phase || null,
        live: p,
        phaseFrac,
        elapsed: (st && st.elapsed_s != null) ? st.elapsed_s : null,
        timeLeft: (st && st.state === "running" && st.time_left) || null,
      };
    }

    // Row 1663. Pure: what is known about the time left, one plain sentence per line (set as textContent). A time comes only
    // from the speed the step under way was measured at (live_stats.py, the task manager's own reading) and says it is an
    // estimate. The whole backup gets none, and the line says why; an earlier import is quoted as what it was, a past fact.
    function _uxImTimeLeftLines(m, t, tf) {
      const tl = m.timeLeft;
      if (!tl) return [];
      const out = [], s = tl.step;
      if (s) {
        const step = t(s.label);
        if (s.done == null) out.push(tf("{step}: how far it is and the time left are not measured.", { step }));
        else {
          const pct = fmtNum(Math.floor(100 * s.done / Math.max(1, s.total)), 0);
          if (s.late) out.push(tf("{step}: {pct}% done. The current batch is taking longer than estimated, so the time left is not known.", { step, pct }));
          else if (s.eta_seconds == null) out.push(tf("{step}: {pct}% done. The time left is not measured yet.", { step, pct }));
          else {
            const e = Number(s.eta_seconds);
            const min = Math.round(e / 60);
            const time = min < 1 ? _uxImDur(Math.max(1, e)) : min < 60 ? _uxDurIso(tf("{n} min", { n: fmtNum(min, 0) })) : _uxImDur(min * 60);
            out.push(tf("{step}: {pct}% done, about {time} left in this step (an estimate, at the speed of its last batches).", { step, pct, time }));
          }
        }
        out.push(t("Time left for the whole backup: not known. The speed of the later steps can only be measured once they run."));
      } else {
        out.push(t("Time left: not known. This step cannot be timed ahead, and the speed of the later steps can only be measured once they run."));
      }
      const p = tl.past;
      if (p) {
        out.push(tf("For comparison: in the import of {date}, the steps after this one took {time}. That backup's library was {size}; this one's is {now}.", {
          date: fmtDateTime(p.started_at), time: _uxImDur(p.seconds), size: _fmtBytes(p.bytes), now: _fmtBytes(p.this_bytes) }));
      }
      return out;
    }

    // The run's title, by its own state. A finished run that left a backup behind
    // does not say "finished" on its own.
    function _uxImRunTitle(m, t) {
      if (m.running) return m.current || m.phase ? t("Importing") : t("Preparing the import");
      if (m.state === "done") return (m.tally.failed || m.tally.unknown) ? t("Import finished with errors")
        : m.tally.leftOut ? t("Import finished, some backups left out") : t("Import finished");
      if (m.state === "stopped") return t("Import stopped");
      if (m.state === "interrupted") return t("Import interrupted");
      if (m.state === "error") return t("Import finished with errors");
      return t("Import");
    }

    // The hover of the percentage, word for word the same in the dialog and the top bar.
    function _uxImPctHover(t) {
      return t("The percentage counts import steps: a backup counts every step of its own import, any other item, an old single-file backup included, counts as one step, and merging the search index after the last one is one more. It is not a share of the data or of the time, so a long step of a large backup can keep it still for hours. The re-index of imported articles continues after the import and is shown in the task manager.");
    }

    function _uxImPctText(pct, tf) {
      return tf("{pct}%", { pct: fmtNum(pct, 0) });
    }

    // A ring drawn over a measured fraction. r = 15.9155 makes the circumference 100,
    // so the dash IS the percentage.
    function _uxImRingSvg(pct, cls) {
      const dash = pct == null ? 0 : pct;
      return `<svg class="${cls}" viewBox="0 0 36 36" aria-hidden="true">`
        + `<circle class="imp-ring-bg" cx="18" cy="18" r="15.9155" fill="none" stroke-width="3.2"/>`
        + `<circle class="imp-ring-fg" cx="18" cy="18" r="15.9155" fill="none" stroke-width="3.2" stroke-linecap="round"`
        + ` stroke-dasharray="${dash} ${100 - dash}" stroke-dashoffset="25"${pct == null ? ' style="display:none"' : ""}/></svg>`;
    }

    // Pure: the hero card's HTML. Every number in it comes from `m`.
    function _uxImHeroHtml(m, t, tf) {
      const hover = esc(_uxImPctHover(t));
      const tone = m.running ? "run" : (m.state === "done" && !m.tally.failed && !m.tally.unknown) ? (m.tally.leftOut ? "warn" : "ok")
        : (m.state === "stopped") ? "warn" : (m.state === "done" || m.state === "error" || m.state === "interrupted") ? "err" : "run";
      const pctTxt = m.pct == null ? "—" : esc(_uxImPctText(m.pct, tf));
      const steps = m.stepsTotal != null
        ? esc(tf("{done} of {total} import steps", { done: fmtNum(m.stepsDone, 0), total: fmtNum(m.stepsTotal, 0) }))
        : esc(t("steps not reported"));
      let now = "";
      if (m.running && m.current) {
        now = `<div class="imp-hero-now"><bdi translate="no" dir="ltr">${esc(m.current.label || m.current.kind || "")}</bdi>`
          + (m.currentN ? ` <span class="muted">${esc(tf("({text})", { text: tf("{done} of {total}", { done: fmtNum(m.currentN, 0), total: fmtNum(m.total, 0) }) }))}</span>` : "")
          + `</div>`;
      }
      let phase = "";
      if (m.running && m.phase) {
        const bits = _uxImPhaseBits({ progress: m.live }, t);
        const bar = m.phaseFrac != null
          ? `<div class="imp-pbar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(m.phaseFrac * 100)}"><span style="width:${(m.phaseFrac * 100).toFixed(1)}%"></span></div>`
          : `<div class="imp-pbar imp-pbar-ind" title="${esc(t("This step publishes no counter, so no percentage is shown for it."))}"><span></span></div>`;
        phase = `<div class="imp-hero-phase">${bits}</div>${bar}`
          + (m.phaseFrac == null ? `<div class="imp-hero-why">${esc(t("This step publishes no counter, so no percentage is shown for it."))}</div>` : "");
      }
      const chip = (cls, label, n, hover) => `<span class="imp-chip imp-chip-${cls}"${hover ? ` title="${esc(hover)}"` : ""}>${ooLabelHtml(esc(label), esc(fmtNum(n, 0)))}</span>`;
      const chips = [chip("ok", t("Done"), m.tally.done)];
      if (m.tally.skipped) chips.push(chip("wait", t("Skipped"), m.tally.skipped));
      if (m.tally.running) chips.push(chip("run", t("Running"), m.tally.running));
      if (m.tally.waiting) chips.push(chip("wait", t("Waiting"), m.tally.waiting));
      if (m.tally.staged) chips.push(chip("warn", t("Merged — not yet saved"), m.tally.staged));
      if (m.tally.stopped) chips.push(chip("warn", t("Stopped"), m.tally.stopped));
      if (m.tally.failed) chips.push(chip("err", t("Failed"), m.tally.failed));
      if (m.tally.unknown) chips.push(chip("warn", t("Unknown"), m.tally.unknown, _uxImUnknownHover(t)));
      if (m.tally.leftOut) chips.push(chip("warn", t("Left out"), m.tally.leftOut));
      // The elapsed time is filled in apart (_uxImRenderHero): it changes every tick, and
      // in this HTML it would rewrite the whole card once a second.
      const elapsed = `<span class="imp-hero-time"></span>`;
      return `<div class="imp-hero-ring imp-tone-${tone}" title="${hover}">${_uxImRingSvg(m.pct, "imp-ring")}`
        + `<span class="imp-ring-pct">${pctTxt}</span></div>`
        + `<div class="imp-hero-body"><div class="imp-hero-top"><b class="imp-hero-title">${esc(_uxImRunTitle(m, t))}</b>${elapsed}</div>`
        + `<div class="imp-hero-steps muted" title="${hover}">${steps}</div>`
        + now + phase + `<div class="imp-hero-left"></div>`
        + `<div class="imp-chips">${chips.join("")}</div></div>`;
    }

    // Plain text (it is set as textContent): the elapsed time, or nothing when unsent.
    function _uxImElapsedText(m, t) {
      return m.elapsed != null ? ooLabelText(t("Elapsed"), _uxImDur(m.elapsed)) : "";
    }

    function _uxImRenderHero(st) {
      const host = document.getElementById("ux-imp-hero");
      if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      if (!st || !(st.items || []).length) { host.hidden = true; _uxPruneRows(host, []); _uxImHeroDialogClass(false); return; }
      const model = _uxImRunModel(st);
      const html = _uxImHeroHtml(model, t, tf);
      host.hidden = false;
      _uxImHeroDialogClass(true, st.state === "running");
      // The ring animates from its old value: the patch replaces the card only when its
      // facts change (never for the elapsed time, set apart below), and the arc is then
      // started from where it was.
      const oldFg = host.querySelector(".imp-ring-fg");
      const oldDash = oldFg ? oldFg.getAttribute("stroke-dasharray") : null;
      _uxPatchRow(host, "hero", html, html);
      const fg = host.querySelector(".imp-ring-fg");
      if (fg && oldDash && oldDash !== fg.getAttribute("stroke-dasharray")) {
        const want = fg.getAttribute("stroke-dasharray");
        fg.setAttribute("stroke-dasharray", oldDash);
        requestAnimationFrame(() => fg.setAttribute("stroke-dasharray", want));
      }
      const time = host.querySelector(".imp-hero-time");
      const txt = _uxImElapsedText(model, t);
      if (time && time.textContent !== txt) time.textContent = txt;
      // The time left, apart for the same reason: it changes while the card's facts do not.
      const left = host.querySelector(".imp-hero-left");
      if (left) {
        const lines = _uxImTimeLeftLines(model, t, tf);
        while (left.children.length > lines.length) left.lastElementChild.remove();
        while (left.children.length < lines.length) left.appendChild(document.createElement("div"));
        lines.forEach((line, i) => { if (left.children[i].textContent !== line) left.children[i].textContent = line; });
      }
    }

    // While the hero shows, the native bar it replaces is hidden by CSS (its own logic
    // is untouched), and while a run RUNS the folder picker above folds away.
    function _uxImHeroDialogClass(on, running) {
      const dlg = document.getElementById("ux-import");
      if (!dlg) return;
      dlg.classList.toggle("imp-has-hero", !!on);
      dlg.classList.toggle("imp-running", !!(on && running));
    }

    // SIMPLE or DETAILED, remembered on this device. Simple hides only repetition and
    // method (the per-backup list of backups that are fine, the run's figures); every
    // caveat, refusal, failure and "not read" stays in both.
    function _uxImGetView() {
      try { return localStorage.getItem("oo.import.view") === "detailed" ? "detailed" : "simple"; }
      catch (_e) { return "simple"; }
    }
    function _uxImSetView(v) {
      const view = v === "detailed" ? "detailed" : "simple";
      try { localStorage.setItem("oo.import.view", view); } catch (_e) { /* storage may be unavailable */ }
      _uxImPaintView(view);
    }
    function _uxImPaintView(view) {
      const box = document.getElementById("ux-imp-queue");
      if (box) box.setAttribute("data-view", view || _uxImGetView());
      const cur = view || _uxImGetView();
      for (const v of ["simple", "detailed"]) {
        const b = document.getElementById("ux-imp-view-" + v);
        if (b) b.setAttribute("aria-pressed", String(v === cur));
      }
    }

    // Pure: the Detailed view's figures about the run, each a label and a value the
    // server published. A field the server did not send is left out, never shown as 0.
    function _uxImFactsRows(st, t, tf) {
      const rows = [];
      const n = (v) => fmtNum(Number(v), 0);
      if (st.started_at) rows.push([t("Started"), (typeof fmtDateTime === "function") ? fmtDateTime(st.started_at * 1000) : ""]);
      if (st.elapsed_s != null) rows.push([t("Elapsed"), _uxImDur(st.elapsed_s)]);
      const steps = st.steps_total ? [st.steps_done, st.steps_total] : [st.stages_done, st.stages_total];
      if (steps[1]) rows.push([t("Import steps finished"), tf("{done} of {total}", { done: n(Math.min(steps[0] || 0, steps[1])), total: n(steps[1]) })]);
      if (st.items_total != null) rows.push([t("Items in this import"), n(st.items_total)]);
      if (st.items_committed != null) rows.push([t("Written to your corpus"), n(st.items_committed)]);
      if (st.items_staged) rows.push([t("Merged — not yet saved"), n(st.items_staged)]);
      if (st.checkpoint && st.checkpoint.k) rows.push([t("Backups written to your corpus at a time"), n(st.checkpoint.k)]);
      // The current backup's own figures, only while the run runs: an ended run can keep its
      // last sub-job's status, and "phase 3 of 3" under a stopped run is not a current fact.
      const p = (st.state === "running" && st.live && (st.live.progress || st.live)) || {};
      if (p.phase_index && p.phase_total && p.phase_index <= p.phase_total) {
        rows.push([t("Phase of the current backup"), tf("{done} of {total}", { done: n(p.phase_index), total: n(p.phase_total) })]);
      }
      if (p.merge_steps) rows.push([t("Merge steps"), tf("{done} of {total}", { done: n(p.merge_step || 0), total: n(p.merge_steps) })]);
      if (p.merge_label) rows.push([t("Table being merged"), String(p.merge_label)]);
      if (p.reindex_total) rows.push([t("Articles re-indexed in this backup"), tf("{done} of {total}", { done: n(p.reindex_done || 0), total: n(p.reindex_total) })]);
      return rows;
    }
    function _uxImRenderFacts(st) {
      const host = document.getElementById("ux-imp-facts");
      if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const rows = st ? _uxImFactsRows(st, t, tf) : [];
      const html = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
      // Through the keyed patch (an unchanged list is not rewritten); no rows, no list.
      if (rows.length) _uxPatchRow(host, "facts", html, html);
      _uxPruneRows(host, rows.length ? ["facts"] : []);
    }

    // ── THE TOP-BAR PILL ─────────────────────────────────────────────────────
    // Painted from the reads the import dialog's ONE chain already makes (it keeps
    // ticking while the dialog is closed, for as long as the run runs). No poll of its
    // own: at boot one read finds a run already in flight and points that same chain at
    // it. A read that fails says "could not be read", never 0% and never blank. The pill
    // keeps a fixed width so nothing beside it moves as the number changes (#3), and it
    // is the FIRST item of the status cluster, so appearing or leaving moves nothing to
    // its right.
    let _ooImpPillHideT = null;
    let _ooImpRunSeen = false;  // a run was read as running on this page: its end is said once
    function _ooImportPillPaint(st, unread) {
      const pill = document.getElementById("imp-pill");
      if (!pill) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const pctEl = document.getElementById("imp-pill-pct");
      const arc = document.getElementById("imp-pill-arc");
      // The ring is static markup; only its arc's length is set (a number, never HTML).
      const setArc = (pct) => { if (arc) { arc.setAttribute("stroke-dasharray", `${pct == null ? 0 : pct} ${100 - (pct == null ? 0 : pct)}`); arc.style.display = pct == null ? "none" : ""; } };
      if (_ooImpPillHideT && (unread || (st && st.state === "running"))) { clearTimeout(_ooImpPillHideT); _ooImpPillHideT = null; }
      if (unread) {
        // Only once a run was being shown: a failed read with no run in sight shows nothing.
        if (pill.hidden) return;
        pill.className = "imp-pill imp-pill-unread";
        if (pctEl) pctEl.textContent = "?";
        setArc(null);
        const why = t("Import status could not be read. The import may still be running; open the import to check.");
        pill.title = why; pill.setAttribute("aria-label", why);
        return;
      }
      if (!st || !(st.items || []).length) { pill.hidden = true; return; }
      const m = _uxImRunModel(st);
      if (m.running) {
        if (!_ooImpRunSeen && typeof mentionPlacesImportStarts === "function") mentionPlacesImportStarts();
        _ooImpRunSeen = true;
      }
      else if (_ooImpRunSeen) {
        _ooImpRunSeen = false;
        // The import ended: if earlier ones left keywords without their country, offer the fill in this import's report and on Home.
        if (typeof loadMentionPlaces === "function") { loadMentionPlaces("home"); loadMentionPlaces("import"); }
      }
      if (!m.running && pill.hidden) return;        // a finished run never brings the pill back
      const tone = m.running ? "run" : (m.state === "done" && !m.tally.failed && !m.tally.unknown) ? (m.tally.leftOut ? "warn" : "ok") : m.state === "stopped" ? "warn" : "err";
      pill.className = "imp-pill imp-pill-" + tone;
      pill.hidden = false;
      const pctTxt = m.pct == null ? "—" : _uxImPctText(m.pct, tf);
      if (pctEl) pctEl.textContent = m.running ? pctTxt : (tone === "ok" ? "✓" : m.state === "stopped" ? "■" : "!");
      // A clean finish is a full ring; any other ending keeps the share it reached.
      setArc(tone === "ok" ? 100 : m.pct);
      const lines = [_uxImRunTitle(m, t)];
      if (m.stepsTotal != null) lines.push(ooLabelText(t("Import steps finished"), tf("{done} of {total}", { done: fmtNum(m.stepsDone, 0), total: fmtNum(m.stepsTotal, 0) }) + " · " + pctTxt));
      else lines.push(t("steps not reported"));
      if (m.current) lines.push(ooLabelText(t("Now"), String(m.current.label || m.current.kind || "")));
      if (m.running && m.phase) lines.push(_uxVolPhase(m.phase, "restore", t) + (m.phaseFrac != null ? " · " + _uxImPctText(Math.floor(m.phaseFrac * 100), tf) : ""));
      if (m.tally.failed) lines.push(ooLabelText(t("Failed"), fmtNum(m.tally.failed, 0)));
      if (m.tally.unknown) lines.push(ooLabelText(t("Unknown"), fmtNum(m.tally.unknown, 0)));
      if (m.tally.leftOut) lines.push(ooLabelText(t("Left out"), fmtNum(m.tally.leftOut, 0)));
      lines.push(_uxImPctHover(t));
      lines.push(t("Click to open the import."));
      // One sentence after another: the shared hover bubble shows a title as flowing text.
      pill.title = lines.map((l) => String(l).replace(/[.\s]+$/, "")).join(". ") + ".";
      pill.setAttribute("aria-label", lines.slice(0, 3).join(". "));
      if (!m.running && !_ooImpPillHideT) {
        // The ending stays in sight for a moment, then the slot empties.
        _ooImpPillHideT = setTimeout(() => { _ooImpPillHideT = null; pill.hidden = true; }, 12000);
      }
    }
    function ooOpenImportFromPill() {
      const dlg = document.getElementById("ux-import");
      if (dlg && dlg.open) return;
      openUnifiedImport();
    }
    // One read at start-up: a run already in flight (a reload, another tab) gets the
    // dialog's chain, which paints the pill from then on. Nothing is read again unless
    // that run is running.
    async function ooImportPillBoot() {
      let st = null;
      try { st = await api("/api/backup/import-queue/status"); } catch (_e) { return; }
      if (st && st.state === "running" && !_uxImWatch) {
        _ooImportPillPaint(st);
        _uxImWatchQueue();
      }
    }

    // REMOVED 2026-09-16 (Q207 = a, R2): `_uxImDetails` and the "Show details"
    // <details> block it filled. It duplicated the queue rows -- label, kind, state,
    // elapsed -- and added exactly one fact they did not carry: the item's PATH. That
    // fact did not go with it: it rides the persisted import report, which is the
    // artifact that survives the tab. Q207 was left BLANK on the answer sheet and took
    // the sheet's default (a), so this is an ASSUMPTION and is reversible: the block
    // was ~20 lines over a payload the server still publishes in full.

    // ── IMPORT HISTORY (Q222 = b: Settings -> Data & backup) ───────────────
    // Every persisted report, newest first. This is where the detail the fresh
    // dialog no longer re-renders actually lives (R1) -- and it outlives the tab,
    // the process and the machine, which the recovered last-completed summary it
    // replaces never did.
    async function loadImportHistory() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const host = document.getElementById("imp-history");
      if (!host) return;
      let reports = null;
      try {
        const r = await api("/api/backup/import-reports");
        reports = (r && r.reports) || [];
      } catch (e) {
        // A failed READ is not an empty history. Saying "no imports yet" here would
        // be a positive claim about the operator's data made from a broken request.
        host.innerHTML = `<span style="color:var(--err)">${esc(t("The import history could not be read."))}</span>`;
        return;
      }
      host.innerHTML = _uxImHistoryHtml(reports, t, tf);
      loadPlantedCheck();
    }

    // ── ROW 604 (R897, R898): FILES A RESTORE BEFORE 0.6 WROTE ──────────────
    // Counts from the saved import reports and the data folder. "Nothing found" is never
    // worded as clean: the line says what this check cannot see. The names come only on
    // "Show which files", from a second read, and are never saved. Nothing is changed.
    const _PLANTED_NOTICE = "Your saved import reports show that a backup restored before version 0.6 wrote files this app does not write: {settings} settings file(s) and {logs} log merge(s), and {files} file(s) in your data folder hold lines a log merge adds. Only import a backup you made or trust. This check reads only the saved import reports and the data folder: a report that was deleted, or a signing key placed under one of this app's own key names on an install that had none, leaves no trace here. A database file may no longer show the added lines after the app has written to it, so this count can be lower than the real one. A backup restored before version 0.6 can carry import reports of its own. This check cannot tell those from this app's reports, so such a backup could change these counts.";
    const _PLANTED_ZERO = "No sign of this in the {n} saved import reports read. This check cannot see a deleted report, a signing key placed under one of this app's own key names, or a database file whose added lines were later written over. A backup restored before version 0.6 could carry import reports of its own that change this result.";
    const _PLANTED_READS = {
      runs: "Move this file out before using the vLLM server.",
      content: "The app reads this file and shows what it holds as its own, though this app did not write it. Moving it out of the data folder removes that from the app.",
      fixed: "The app reads this file, and what it holds was not written by this app. Moving it out of the data folder returns what it sets to the defaults.",
      maybe: "This file is in a folder the app uses, and the app may read it. Moving it out of the data folder removes what it adds.",
    };
    const _PLANTED_READS_ORDER = ["runs", "content", "fixed", "maybe", "no"];

    async function loadPlantedCheck() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const host = document.getElementById("imp-planted");
      if (!host) return;
      let counts = null;
      try {
        counts = ((await api("/api/backup/planted-check")) || {}).counts || null;
      } catch (_e) { counts = null; }
      host.innerHTML = _plantedCountsHtml(counts, t, tf);
      const btn = host.querySelector("[data-planted-show]");
      if (btn) btn.addEventListener("click", () => _plantedShowFiles(host, t));
    }

    // Pure: what the counts line SAYS. A failed read is said as such, never as nothing found.
    function _plantedCountsHtml(counts, t, tf) {
      if (!counts) {
        return `<span style="color:var(--err)">${esc(t("The check of saved import reports could not be run."))}</span>`;
      }
      const found = (counts.settings_restores_outside_list || 0) + (counts.log_merges_outside_list || 0)
        + (counts.data_files_with_log_header || 0);
      if (!found) {
        return `<span class="muted">${esc(tf(_PLANTED_ZERO, { n: fmtNum(Number(counts.reports_read || 0), 0) }))}</span>`;
      }
      const text = tf(_PLANTED_NOTICE, {
        settings: fmtNum(Number(counts.settings_restores_outside_list || 0), 0),
        logs: fmtNum(Number(counts.log_merges_outside_list || 0), 0),
        files: fmtNum(Number(counts.data_files_with_log_header || 0), 0),
      });
      return `<div class="card-caveat">${esc(text)}</div>`
        + `<button type="button" class="btn" data-planted-show style="margin-top:6px">${esc(t("Show which files"))}</button>`
        + `<div data-planted-files style="margin-top:6px"></div>`;
    }

    async function _plantedShowFiles(host, t) {
      const out = host.querySelector("[data-planted-files]");
      if (!out) return;
      let data = null;
      try { data = await api("/api/backup/planted-check/files"); } catch (_e) { data = null; }
      out.innerHTML = data ? _plantedFilesHtml(data, t)
        : `<span style="color:var(--err)">${esc(t("The check of saved import reports could not be run."))}</span>`;
    }

    // What one appended app file's line says: the measured effect for its kind (row 604 measurements).
    function _plantedAppendedLine(e) {
      if (e.kind === "database") {
        return ["Database: it still opens and every row is there. The added lines sit after the end of the database, which ignores them."];
      }
      if (e.kind === "settings" && e.row_present === true) return ["Settings file: your settings are kept in the database, so the added lines are not read."];
      if (e.kind === "settings" && e.row_present === false) return ["Settings file: the app still reads your settings from this file, and the added lines make it unreadable, so the app uses the default settings. Saving your settings again in the app stores them again in the database."];
      if (e.kind === "connection" && e.row_present === true) return ["Connection settings file: your choice is kept in the database, so the added lines are not read."];
      if (e.kind === "connection" && e.row_present === false) return ["Connection settings file: the app still reads your choice from this file, and the added lines make it unreadable, so connections stay closed until you choose again."];
      if (e.kind === "consent") return ["Notice acceptance file: the added lines make it unreadable, so the app asks you to accept the notice again."];
      return ["Other file: what the added lines do to it was not measured."];
    }

    // Pure: the two lists. Files that run with the vLLM server come first (R899).
    function _plantedFilesHtml(data, t) {
      const parts = [`<p class="hint" style="margin:0 0 6px">${esc(t("These names are shown on this screen only. They are not saved in diagnostics, exports or logs."))}</p>`];
      const created = (data.created || []).slice().sort((a, b) =>
        _PLANTED_READS_ORDER.indexOf(a.reads) - _PLANTED_READS_ORDER.indexOf(b.reads) || String(a.name).localeCompare(String(b.name)));
      if (created.length) {
        parts.push(`<h4 style="margin:6px 0 2px">${esc(t("Files a restore created under names this app does not write"))}</h4>`);
        const rows = created.map((e) => {
          const why = _PLANTED_READS[e.reads] || "You can move these out of the data folder; the app does not need them.";
          return `<li><bdi style="overflow-wrap:anywhere"><code>${esc(e.name)}</code></bdi> · ${esc(t(why))}</li>`;
        });
        parts.push(`<ul style="margin:0 0 6px">${rows.join("")}</ul>`);
      }
      const appended = data.appended || [];
      if (appended.length) {
        parts.push(`<h4 style="margin:6px 0 2px">${esc(t("Files this app uses that a restore added lines to"))}</h4>`);
        parts.push(`<p style="margin:0 0 4px">${esc(t("These are files the app uses, with added lines it did not write. Do not move them."))}</p>`);
        const rows = appended.map((e) => `<li><bdi style="overflow-wrap:anywhere"><code>${esc(e.name)}</code></bdi> · `
          + _plantedAppendedLine(e).map((s) => esc(t(s))).join(" ") + `</li>`);
        parts.push(`<ul style="margin:0">${rows.join("")}</ul>`);
      }
      if (!created.length && !appended.length) {
        parts.push(`<span class="muted">${esc(t("None of the files these reports name is still in the data folder."))}</span>`);
      }
      return parts.join("");
    }

    // Pure, so what the list SAYS is assertable rather than the identifiers appearing
    // in the source. Three honesty rules: an unreadable report's article figure is
    // ABSENT (never 0); a run that did not complete is labelled and its figure reads
    // PLANNED; and an empty list is an honest empty state, never a blank div.
    function _uxImHistoryHtml(reports, t, tf) {
      if (!reports || !reports.length) {
        return `<span class="muted">${esc(t("No imports recorded yet."))}</span>`;
      }
      return reports.map((r) => {
        const bits = [];
        bits.push(`<b>${esc(fmtDateTime(r.created_at))}</b>`);
        if (r && r.kind === "leftout") {
          // Row 1246: the backups an import left out, named with why and what went with them, in the import window's own
          // sentences. No article figure: they added none, and "not recorded" would say a count was lost.
          bits.push(`<span style="color:var(--caveat)">${esc(ooLabelText(t("Left out"), fmtNum(Number(r.left_out_total || 0), 0)))}</span>`);
          const href = `/api/backup/import-reports/${encodeURIComponent(r.filename)}?format=md`;
          bits.push(`<a href="${href}" target="_blank" rel="noopener">${esc(t("open report"))}</a>`);
          return `<div>${bits.join(" \u00b7 ")}${_uxImLeftOutHtml({ left_out: r.left_out }, t, tf)}</div>`;
        }
        if (r.kind) bits.push(`<span class="muted">${esc(r.kind)}</span>`);
        // The backup it came from (I7), isolated for RTL like every folder name (I12).
        if (r.label) bits.push(`<bdi style="overflow-wrap:anywhere">${esc(r.label)}</bdi>`);
        if (r.articles != null) {
          const n = fmtNum(Number(r.articles), 0);
          bits.push(r.articles_basis === "planned"
            ? esc(tf("{n} articles planned", { n }))
            : esc(tf("{n} articles", { n })));
        } else {
          bits.push(`<span class="muted">${esc(t("article count not recorded"))}</span>`);
        }
        if (r.outcome && r.outcome !== "ok") {
          bits.push(`<span style="color:var(--err)">${esc(t("did not complete"))} (${esc(r.outcome)})</span>`);
        }
        const href = `/api/backup/import-reports/${encodeURIComponent(r.filename)}?format=md`;
        bits.push(`<a href="${href}" target="_blank" rel="noopener">${esc(t("open report"))}</a>`);
        return `<div>${bits.join(" \u00b7 ")}</div>`;
      }).join("");
    }

    // ── DIFFERENCES FROM RESTORES (R61, item 12) ─────────────────────────────
    // The other value a restore brought for a deduced item this machine already had. The
    // machine's own value is what every other surface shows and nothing here changes that; the
    // buttons keep or discard, each on ONE item (or one restore, after a count confirmation).
    const _ALT_TABLES = {
      keyword_translations: "Translation of a keyword",
      article_title_translations: "Title and summary (≈)",
      article_analyses: "AI analysis",
      ai_keyword: "AI keyword",
      article_mentioned_dates: "Date mentioned in an article",
      law_revision_summaries: "Law change summary",
      places: "Place",
      wikidata_items: "Wikidata item",
    };
    const _ALT_FIELDS = {
      text: "Text", title: "Title", summary: "Summary", result: "Result", status: "Status",
      confidence: "Confidence", extractor: "Extractor", snippet: "Snippet",
      confirmed: "Confirmed", evidence: "Evidence", prompt_version: "Prompt version",
      language: "Language", source_lang: "Source language",
      // places and Wikidata items (R71 b)
      name: "Name", kind: "Kind", qid: "Wikidata item", names_json: "Names", population: "Population",
      country: "Country", country_alpha3: "Country (alpha-3)", lat: "Latitude", lon: "Longitude",
      gazetteer_vintage: "Gazetteer vintage", as_of: "As of", resolved_qid: "Resolved to",
      labels_json: "Labels", descriptions_json: "Descriptions", claims_json: "Claims",
      lastrevid: "Wikidata revision", fetched_at: "Read on",
    };

    // Directionality isolates around a name set inside a translated sentence: a model name such
    // as granite4.1:3b would otherwise be reordered by the surrounding right-to-left text.
    function _altIso(v) { return "\u2068" + String(v) + "\u2069"; }

    function _altProv(p, t, tf) {
      if (!p) return `<span class="muted">${esc(t("not recorded"))}</span>`;
      const by = p.kind === "human"
        ? t("By a person (confirm or reject)")
        : ((p.version && p.kind === "model") ? tf("By {producer}, prompt {version}", { producer: _altIso(p.producer || "?"), version: _altIso(p.version) })
                      : tf("By {producer}", { producer: _altIso(p.producer || "?") }));
      // R800: the stored "origin" is the key that signed the restore, shown as whose key it is.
      const where = p.arrived
        ? tf("Arrived in the restore of {date}", { date: _altIso(fmtDateTime(p.arrived.at)) })
          + " \u00b7 " + backupSignerWords(p.signed_by, p.origin, t, tf)
        : t("Made here");
      return `<span title="${esc("oo.prov/1 " + JSON.stringify(p))}">${esc(by)} \u00b7 <bdi>${esc(where)}</bdi></span>`;
    }

    function _altSide(label, vals, differing, prov, t, tf) {
      const rows = vals ? Object.keys(vals).map((k) => {
        const v = vals[k];
        const mark = differing.indexOf(k) >= 0 ? " style=\"font-weight:600\"" : "";
        return `<div${mark}><span class="muted">${esc(t(_ALT_FIELDS[k] || k))}:</span> `
          + `<bdi style="white-space:pre-wrap;overflow-wrap:anywhere">${v == null ? "\u2014" : esc(String(v))}</bdi></div>`;
      }).join("") : `<span class="muted">${esc(t("The row this differs from is gone."))}</span>`;
      return `<div style="flex:1 1 260px;min-width:0"><b>${esc(t(label))}</b>`
        + `<div style="max-height:9em;overflow:auto;margin:4px 0">${rows}</div>`
        + `<div class="hint">${_altProv(prov, t, tf)}</div></div>`;
    }

    // Which item a difference is about, from the identity the restore recorded. Values only,
    // no labels to translate: a term with its languages, a date, a kind, a law document.
    function _altAbout(it) {
      const i = it.identity || {};
      const arrow = " \u2192 ";   // the language codes around it are Latin runs, so it reads left to right
      let bits = [];
      if (it.table === "keyword_translations") {
        bits = [i.term, [i.source_lang, i.target_lang].filter(Boolean).join(arrow)];
      } else if (it.table === "article_title_translations") {
        bits = [i.target_lang];
      } else if (it.table === "article_analyses") {
        bits = [i.kind];
      } else if (it.table === "ai_keyword") {
        bits = [i.kind, i.term];
      } else if (it.table === "article_mentioned_dates") {
        bits = [i.mentioned_on, i.precision];
      } else if (it.table === "law_revision_summaries") {
        bits = [i.jurisdiction, i.document_url, i.revision_content_hash ? String(i.revision_content_hash).slice(0, 10) : null];
      } else if (it.table === "places") {
        bits = [i.place_id];
      } else if (it.table === "wikidata_items") {
        bits = [i.qid];
      }
      bits = bits.filter((b) => b != null && b !== "");
      return bits.length ? `<div class="hint"><bdi style="overflow-wrap:anywhere">${esc(bits.join(" \u00b7 "))}</bdi></div>` : "";
    }

    function _altHtml(rep, t, tf) {
      if (!rep.items.length) return `<span class="muted">${esc(t("No differences to show."))}</span>`;
      const head = rep.batches.map((b) => {
        const n = b.pending + b.kept;
        return `<div style="margin-top:8px"><b>${esc(tf("Restore of {date}", { date: fmtDateTime(b.imported_at) }))}</b>`
          + ` \u00b7 <bdi>${esc(backupSignerWords(b.signed_by, b.origin, t, tf))}</bdi>`
          + ` \u00b7 ${esc(tf("{n} not yet looked at", { n: b.pending }))}`
          + (b.swapped ? ` \u00b7 ${esc(tf("{n} swapped", { n: b.swapped }))}` : "")
          + (n > 0 ? ` <button class="secondary tiny" data-on-click="altDiscardBatch(${Number(b.id)}, ${Number(n)})">${esc(t("Discard all from this restore"))}</button>` : "")
          + `</div>`;
      }).join("");
      const cards = rep.items.map((it) => {
        const art = it.article ? `<div class="hint"><bdi>${esc(it.article.title || "")}</bdi></div>` : "";
        const id = Number(it.id);
        const sw = it.swapped === true;
        // A swapped item shows the RESTORE's value in the app: say which side is which by role.
        const sides = sw
          ? _altSide("Shown in the app", it.local, it.differing, it.local_provenance, t, tf)
            + _altSide("Kept alongside", it.imported, it.differing, it.imported_provenance, t, tf)
          : _altSide("This machine", it.local, it.differing, it.local_provenance, t, tf)
            + _altSide("From the restore", it.imported, it.differing, it.imported_provenance, t, tf);
        const note = sw ? `<div class="hint" style="margin-top:4px">${esc(t("You chose the restore’s value. The value shown before is kept beside it, and switching back restores it."))}</div>` : "";
        return `<div class="card" style="margin-top:8px;padding:8px">`
          + `<div><b>${esc(t(_ALT_TABLES[it.table] || it.table))}</b></div>${art}${_altAbout(it)}`
          + `<div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:4px">${sides}</div>${note}`
          + `<div class="row" style="gap:6px;flex-wrap:wrap;margin-top:6px">`
          + (it.status === "pending" ? `<button class="secondary tiny" data-on-click="altAct(${id}, 'keep')">${esc(t("Keep both"))}</button>` : "")
          + (it.local ? `<button class="secondary tiny" data-on-click="altAct(${id}, 'swap')" title="${esc(sw ? t("Show the value kept alongside in the app instead. The one shown now is kept beside it, so you can switch again.") : t("Show the restore’s value in the app instead. Your current value is kept beside it, so you can switch back."))}">${esc(sw ? t("Switch back to the previous value") : t("Use the restore’s value instead"))}</button>` : "")
          + `<button class="secondary tiny" data-on-click="altAct(${id}, 'discard')">${esc(sw ? t("Discard the kept value") : t("Discard the restore’s value"))}</button>`
          + `</div></div>`;
      }).join("");
      const more = rep.total > rep.items.length
        ? `<p class="hint">${esc(tf("Showing {n} of {total}", { n: rep.items.length, total: rep.total }))}`
          + ` <button class="secondary tiny" data-on-click="altMore()">${esc(tf("Show more ({n})", { n: rep.total - rep.items.length }))}</button></p>` : "";
      return head + cards + more;
    }

    // The rows shown so far. A page is read by OFFSET and appended, so "Show more" never re-reads
    // what is already on screen and has no ceiling of its own.
    let _altRep = null;

    async function _altFetch(offset) {
      const sel = document.getElementById("alt-status");
      return api("/api/backup/alternates?limit=50&offset=" + offset + "&status="
        + encodeURIComponent(sel ? sel.value : "pending"));
    }

    async function loadAlternates(more) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const host = document.getElementById("alt-body");
      if (!host) return;
      try {
        if (more === true && _altRep) {
          const page = await _altFetch(_altRep.items.length);
          _altRep = Object.assign({}, page, { items: _altRep.items.concat(page.items) });
        } else {
          _altRep = await _altFetch(0);
        }
        const rep = _altRep;  // row 366: drawn again from what was read, in the language the operator switches to
        ooLiveHtml(host, () => _altHtml(rep, t, tf));
      } catch (e) {
        // A failed read is not "no differences": that would be a claim about the data.
        ooLiveHtml(host, () => `<span style="color:var(--err)">${esc(t("The differences could not be read."))}</span>`);
      }
    }

    function altMore() { return loadAlternates(true); }

    async function altAct(id, verb) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const it = _altRep && _altRep.items.find((x) => Number(x.id) === Number(id));
      let path = "/api/backup/alternates/" + encodeURIComponent(id) + "/" + verb;
      if (verb === "discard" && it && it.swapped) {
        // The only copy of the value that was shown before the swap: never on a single click.
        if (!confirm(t("Discard the value that was shown before the swap? It is the only copy, and this cannot be undone."))) return;
        path += "?confirm=true";
      }
      try {
        await api(path, { method: "POST" });
      } catch (e) {
        toast(t("Could not apply that:") + " " + (e.message || e), "err");
      }
      loadAlternates();
    }

    async function altDiscardBatch(batchId, n) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      if (!confirm(tf("Discard the {n} differences this restore brought? The values on this machine are not changed.", { n }))) return;
      try {
        await api("/api/backup/alternates/batch/" + encodeURIComponent(batchId) + "/discard", { method: "POST" });
      } catch (e) {
        toast(t("Could not apply that:") + " " + (e.message || e), "err");
      }
      loadAlternates();
    }

    // Row 428 (R835 (b)): the safety copies in the data folder, each one the app recorded when it made it, with ONE Delete
    // button per copy (never a "delete all"). Built from DOM nodes and textContent, never markup: a file name is data. The
    // list loads when the section is opened, and again after each delete, so it says what the folder holds now.
    // A language switch redraws the open list in the new language (the list host is data-i18n-dyn).
    document.addEventListener("oo:langchange", () => {
      const box = document.getElementById("ux-imp-copies");
      if (box && box.open) _uxSafetyCopiesLoad();
    });

    function _uxSafetyCopiesReset() {
      const box = document.getElementById("ux-imp-copies");
      if (!box) return;
      box.open = false;
      const list = document.getElementById("ux-imp-copies-list");
      if (list) list.replaceChildren();
      if (!box.dataset.wired) {
        box.dataset.wired = "1";
        box.addEventListener("toggle", () => { if (box.open) _uxSafetyCopiesLoad(); });
      }
    }

    function _uxSafetyCopiesLine(text, cls) {
      const d = document.createElement("div");
      if (cls) d.className = cls;
      d.textContent = text;
      return d;
    }

    async function _uxSafetyCopiesLoad() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const list = document.getElementById("ux-imp-copies-list");
      if (!list) return;
      let d = null;
      try { d = await api("/api/backup/safety-copies"); } catch (e) {
        list.replaceChildren(_uxSafetyCopiesLine(t("The safety copies could not be read.") + " " + (e.message || e), "card-caveat"));
        return;
      }
      const rows = [];
      const copies = (d && d.copies) || [];
      if (d && d.count == null) {
        rows.push(_uxSafetyCopiesLine(t("The safety copies could not be read."), "card-caveat"));
      } else if (!copies.length && !(d.unrecorded > 0) && !((d.leftovers || []).length)) {
        rows.push(_uxSafetyCopiesLine(t("No safety copies in your data folder."), "hint"));
      }
      const busy = (d && d.busy && d.busy.length) ? true : false;
      if (busy) rows.push(_uxSafetyCopiesLine(t("A safety copy cannot be deleted while an import, restore, backup, snapshot or erase is running."), "card-caveat"));
      for (const c of copies) {
        const row = document.createElement("div");
        row.className = "row";
        row.style.gap = "8px";
        row.style.alignItems = "center";
        const name = document.createElement("bdi");
        name.setAttribute("translate", "no");
        name.dir = "ltr";
        name.textContent = String(c.name);
        const facts = document.createElement("span");
        facts.className = "muted";
        facts.textContent = tf("{size} · made {date}", { size: humanBytes(c.bytes || 0), date: String(c.made_at || "").replace("T", " ").replace("+00:00", " UTC") });
        row.append(name, facts);
        if (c.deletable && !busy) {
          const btn = document.createElement("button");
          btn.className = "tiny secondary";
          btn.type = "button";
          btn.textContent = t("Delete");
          btn.addEventListener("click", () => _uxSafetyCopyDelete(btn, c, (d.count || 0) === 1));
          row.append(btn);
        } else if (c.reason) {
          const why = document.createElement("span");
          why.className = "hint";
          why.textContent = t(String(c.reason));
          row.append(why);
        }
        if (c.note) {
          // Row 1046 (R1035): a copy whose restore stopped before it replaced the corpus
          const note = document.createElement("span");
          note.className = "hint";
          note.textContent = t(String(c.note));
          row.append(note);
        }
        rows.push(row);
      }
      const kept = _uxKeptCopiesLine(((d && d.kept) || {}).n, ((d && d.kept) || {}).bytes);
      if (kept) rows.push(kept);
      // Row 1048 (R1036, R1039): copies an interrupted encryption left beside a store; what each is comes from its own first bytes
      for (const c of ((d && d.leftovers) || [])) {
        const row = document.createElement("div");
        row.className = "row";
        row.style.gap = "8px";
        row.style.alignItems = "center";
        const name = document.createElement("bdi");
        name.setAttribute("translate", "no");
        name.dir = "ltr";
        name.textContent = String(c.name);
        const facts = document.createElement("span");
        facts.className = "muted";
        facts.textContent = tf("{size} · left by an encryption that did not finish", { size: humanBytes(c.bytes || 0) }) + " · " + _uxLeftoverKind(c.kind);
        row.append(name, facts);
        if (!busy) {
          const btn = document.createElement("button");
          btn.className = "tiny secondary";
          btn.type = "button";
          btn.textContent = t("Delete");
          btn.addEventListener("click", () => _uxLeftoverDelete(btn, c));
          row.append(btn);
        }
        rows.push(row);
      }
      if (d && d.unrecorded > 0) {
        rows.push(_uxSafetyCopiesLine(tf("{n} more could not be identified as copies this app made, so they are not offered here. You can delete them by hand from your data folder.", { n: fmtNum(d.unrecorded, 0) }), "hint"));
      }
      // Row 1497: what else is unencrypted, from the same list as the encryption panel; the two kinds above are not said twice
      let more = null;
      try { more = await api("/api/backup/unencrypted-files"); } catch (_e) { more = null; }
      if (!more || more.unread == null) rows.push(_uxSafetyCopiesLine(t("The app could not look for unencrypted copies."), "card-caveat"));
      else {
        const files = (more.files || []).filter((f) => f.kind !== "pre_restore" && f.kind !== "export");
        if (files.length || more.unread > 0) {
          const head = _uxSafetyCopiesLine(tf("Other files that are not encrypted, or whose encryption could not be checked: {n}", { n: fmtNum(files.length, 0) }));
          head.style.fontWeight = "600";
          rows.push(head, ..._unencryptedRows(more, files, _uxSafetyCopiesLoad));
        }
      }
      list.replaceChildren(...rows);
    }

    // Row 1497: the unencrypted files the app finds, one line each, from the one list both places draw (the encryption panel, and
    // Import, Safety copies, which already lists a restore's copies and an unfinished encryption's above). Nothing is selected
    // beforehand and there is no "erase all": each file has its own button, only where the server offers it, and its own question.
    function _unencryptedKind(f) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const words = {
        pre_encrypt: t("copy made just before an encryption"), pre_restore: t("safety copy made before an import or a restore"),
        damaged: t("the database as it was before a repair"), pre_rebuild: t("the database as it was before a rebuild"),
        repair_work: t("working file of a repair"), rebuild_work: t("working file of a rebuild"),
        replaced: t("the unencrypted database an encryption replaced"), export: t("copy left by an encryption that did not finish"),
        copy_work: t("copy left by an encryption that did not finish"),
        old_part: t("earlier copy of a library part"), work_folder: t("working folder of a backup, a restore or a snapshot that was cut short"),
        anchors: t("the custody log's local anchor book"), key: t("a signing key"),
      };
      const store = f.store && !["pre_restore", "old_part"].includes(f.kind) ? " · " + _atRestStoreLabel(f.store) : "";
      return (words[f.kind] || String(f.kind)) + store;
    }

    function _unencryptedRows(d, files, reload) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const busy = !!(d.busy && d.busy.length);
      const rows = files.map((f) => {
        const row = document.createElement("div");
        row.className = "row";
        row.style.gap = "8px";
        row.style.alignItems = "center";
        row.style.flexWrap = "wrap";
        const name = document.createElement("bdi");
        name.setAttribute("translate", "no");
        name.dir = "ltr";
        name.style.overflowWrap = "anywhere";
        name.textContent = String(f.name);
        const facts = document.createElement("span");
        facts.className = "muted";
        facts.textContent = _unencryptedKind(f) + " · " + tf("{size} · changed {date}", { size: humanBytes(f.bytes || 0), date: _unencryptedDate(f) }) + " · "
          + (f.state === "plaintext" ? t("not encrypted") : t("whether it is encrypted could not be read"));
        row.append(name, facts);
        if (f.encrypt && !busy) {  // row 1497, second part: kept, and no longer readable by anyone who can read the disk
          const enc = document.createElement("button");
          enc.className = "tiny";
          enc.type = "button";
          enc.textContent = t("Encrypt");
          enc.setAttribute("aria-label", t("Encrypt") + " " + String(f.name));
          enc.addEventListener("click", () => _unencryptedEncrypt(enc, f, reload));
          row.append(enc);
        }
        if (f.erase && !busy) {
          const btn = document.createElement("button");
          btn.className = "tiny danger";
          btn.type = "button";
          btn.textContent = t("Erase");
          btn.setAttribute("aria-label", t("Erase") + " " + String(f.name));
          btn.addEventListener("click", () => _unencryptedErase(btn, f, reload));
          row.append(btn);
        } else if (f.why) {
          const why = document.createElement("span");
          why.className = "hint";
          why.textContent = t(String(f.why));
          row.append(why);
        }
        return row;
      });
      if (busy && files.some((f) => f.erase)) rows.unshift(_uxSafetyCopiesLine(t("Nothing can be erased while an import, restore, backup, encryption, repair, rebuild or erase is running."), "card-caveat"));
      else if (busy && files.some((f) => f.encrypt)) rows.unshift(_uxSafetyCopiesLine(t("Nothing can be encrypted while an import, restore, backup, encryption, repair, rebuild or erase is running."), "card-caveat"));
      if (d.unread > 0) rows.push(_uxSafetyCopiesLine(tf("Files or folders that could not be looked at: {n}", { n: fmtNum(d.unread, 0) }), "card-caveat"));
      return rows;
    }

    // What the copies kept until a later import or restore is checked cost in room (row 1497), or null when there is none.
    function _uxKeptCopiesLine(n, bytes) {
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      return n > 0 ? _uxSafetyCopiesLine(tf("Safety copies kept until a later import or restore has completed and been checked: {n} ({size}).", { n: fmtNum(n, 0), size: humanBytes(bytes || 0) }), "hint") : null;
    }

    function _unencryptedDate(f) {
      return String(f.changed_at || "").replace("T", " ").replace("+00:00", " UTC");
    }

    // The encryption panel's list: shown for a library that is not plaintext, and always with where the app looks and what it
    // cannot find, so an empty list is never read as "no unencrypted copy exists".
    let _unencryptedSeq = 0;
    async function _unencryptedPanel() {
      const box = $("atrest-unencrypted"), doc = _atRestDoc;
      if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const mine = ++_unencryptedSeq;
      if (!doc || !doc.corpus || ["plaintext", "absent", "n/a"].includes(doc.corpus.state)) { box.replaceChildren(); return; }
      let d = null;
      try { d = await api("/api/backup/unencrypted-files"); } catch (_e) { d = null; }
      if (mine !== _unencryptedSeq) return;  // a newer read draws the list
      const where = _uxSafetyCopiesLine(t("The app looks in the data folder, beside each database, in the keys and library parts folders, and in the backup folders it remembers that are connected now. It cannot find a copy that was moved or made elsewhere. If a database was a link to a file elsewhere, versions up to 0.7.0 replaced the link with the encrypted database, and the old unencrypted file may still be where the link led: the app cannot name it, so look for it there."), "caveat");
      if (!d || d.unread == null) {
        box.replaceChildren(_uxSafetyCopiesLine(t("The app could not look for unencrypted copies."), "caveat"), where);
        return;
      }
      const files = d.files || [];
      const head = _uxSafetyCopiesLine(files.length ? tf("Files that are not encrypted, or whose encryption could not be checked: {n}", { n: fmtNum(files.length, 0) })
        : t("No unencrypted copy was found in the places the app looks."));
      head.style.fontWeight = "600";
      const kept = _uxKeptCopiesLine((d.kept || {}).n, (d.kept || {}).bytes);
      const rows = _unencryptedRows(d, files, _unencryptedPanel);
      const old = !files.length && doc.at_rest && doc.at_rest.old_library;  // row 1642: named above, so never "none was found"
      box.replaceChildren(...(old ? [] : [head]), ...rows, ...(kept ? [kept] : []), where);
    }

    async function _unencryptedEncrypt(btn, f, reload) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      if (!confirm(tf("Encrypt {name} ({size}, changed {date}) with the passphrase your library is open with? It keeps its name. The encrypted version is made and checked first, then the unencrypted one is deleted, and overwritten first where the system allows it (not on Windows). It needs about as much free space as the file, and a large file can take a while.", { name: String(f.name), size: humanBytes(f.bytes || 0), date: _unencryptedDate(f) })
        + "\n\n" + t("On an SSD or a copy-on-write file system (APFS, btrfs, ZFS), the drive may still keep old copies of its blocks."))) return;
      btn.disabled = true;
      try {
        const r = await api("/api/backup/unencrypted-files/encrypt", { method: "POST",
          body: JSON.stringify({ place: String(f.place), name: String(f.name), id: String(f.id), confirm: true }) });
        const said = t(String((r && r.message) || "It could not be encrypted."));
        if (r && r.encrypted) toast(said + (r.note ? " " + t(String(r.note)) : ""));
        else toast(said, "err");
      } catch (e) {
        toast(t("It could not be encrypted.") + " " + String((e && e.message) || e), "err");
      }
      reload();
    }

    async function _unencryptedErase(btn, f, reload) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      let msg = tf("Erase {name} ({size}, changed {date})? It is overwritten, then deleted. This cannot be undone.", { name: String(f.name), size: humanBytes(f.bytes || 0), date: _unencryptedDate(f) })
        + "\n\n" + _unencryptedKind(f);
      if (f.kind === "damaged") msg += "\n\n" + t("It may hold rows the repair could not read, which are then nowhere else.");
      if (f.checks_store) msg += "\n\n" + t("The database it is a copy of is checked first, which can take minutes for a large one. If the check finds a problem, nothing is erased.");
      msg += "\n\n" + t("On an SSD or a copy-on-write file system (APFS, btrfs, ZFS), the drive may still keep old copies of its blocks.");
      if (!confirm(msg)) return;
      btn.disabled = true;
      try {
        const r = await api("/api/backup/unencrypted-files/erase", { method: "POST",
          body: JSON.stringify({ place: String(f.place), name: String(f.name), id: String(f.id), confirm: true }) });
        if (r && r.removed) _uxDeletedToast(r);
        else toast(t(String((r && r.message) || "It could not be erased.")) + (r && r.reason ? " (" + String(r.reason) + ")" : ""), "err");
      } catch (e) {
        toast(t("It could not be erased.") + " " + String((e && e.message) || e), "err");
      }
      reload();
    }

    function _uxLeftoverKind(kind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (kind === "encrypted") return t("encrypted, by its first bytes; possibly incomplete");
      if (kind === "plaintext") return t("not encrypted");
      return t("whether it is encrypted could not be read");
    }

    // One toast for a delete that overwrote first (rows 1046/1048): the outcome, the limit, and the measured free space.
    function _uxDeletedToast(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      let msg = t(String(r.message || ""));
      if (r.note) msg += " " + t(String(r.note));
      if (typeof r.freed === "number" && r.freed > 0) msg += " " + tf("Free space on that drive went up by {size}.", { size: humanBytes(r.freed) });
      toast(msg, r.overwritten === "partial" ? "err" : undefined);
    }

    async function _uxLeftoverDelete(btn, c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      let msg = tf("Delete the leftover copy {name} ({size})? An encryption that did not finish left it beside one of your stores.", { name: String(c.name), size: humanBytes(c.bytes || 0) });
      if (c.kind === "encrypted") msg += "\n\n" + t("Its first bytes read as encrypted. It may be incomplete; your store itself is not changed.");
      else msg += "\n\n" + t("It may not be encrypted, so it is overwritten before it is deleted, which can take a while for a large file. On an SSD or a copy-on-write file system, the drive may still keep old copies of its blocks.");
      if (!confirm(msg)) return;
      btn.disabled = true;
      let r = null;
      try {
        r = await api("/api/backup/leftover-copies/delete", { method: "POST", body: JSON.stringify({ name: String(c.name), confirm: true }) });
      } catch (e) {
        toast(tf("The leftover copy could not be deleted: {reason}.", { reason: String((e && e.message) || e) }), "err");
      }
      if (r && r.removed) _uxDeletedToast(r);
      else if (r) {
        // the server's sentence first (it says when the file was already overwritten), then the system's reason (final read)
        toast(r.message
          ? t(String(r.message)) + (r.reason ? " (" + String(r.reason) + ")" : "")
          : (r.reason
            ? tf("The leftover copy could not be deleted: {reason}.", { reason: String(r.reason) })
            : t("The leftover copy could not be deleted.")), "err");
      }
      _uxSafetyCopiesLoad();
    }

    async function _uxSafetyCopyDelete(btn, c, onlyOne) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const date = String(c.made_at || "").replace("T", " ").replace("+00:00", " UTC");
      let msg = tf("Delete the safety copy {name} ({size}, made {date})?", { name: String(c.name), size: humanBytes(c.bytes || 0), date });
      if (onlyOne) msg += "\n\n" + t("It is the only safety copy of your corpus.");
      // Rows 1046/1048 (R1039): a plaintext or unread copy is overwritten before it is deleted
      if (c.plaintext === true) msg += "\n\n" + t("This copy is not encrypted, so it is overwritten before it is deleted, which can take a while for a large copy. On an SSD or a copy-on-write file system, the drive may still keep old copies of its blocks.");
      else if (c.plaintext !== false) msg += "\n\n" + t("Whether this copy is encrypted could not be read, so it is overwritten before it is deleted, which can take a while for a large copy. On an SSD or a copy-on-write file system, the drive may still keep old copies of its blocks.");
      if (!confirm(msg)) return;
      btn.disabled = true;
      let r = null;
      try {
        r = await api("/api/backup/safety-copies/delete", { method: "POST", body: JSON.stringify({ name: String(c.name), confirm: true }) });
      } catch (e) {
        toast(tf("The safety copy could not be deleted: {reason}.", { reason: String((e && e.message) || e) }), "err");
      }
      if (r && r.removed && r.overwritten) _uxDeletedToast(r);
      else if (r && r.removed) {
        toast(typeof r.freed === "number" && r.freed > 0
          ? tf("Safety copy deleted. Free space on that drive went up by {size}.", { size: humanBytes(r.freed) })
          : t("Safety copy deleted."));
      } else if (r) {
        // the server's sentence first (it says when the file was already overwritten), then the system's reason (final read)
        toast(r.message
          ? t(String(r.message)) + (r.reason ? " (" + String(r.reason) + ")" : "")
          : (r.reason
            ? tf("The safety copy could not be deleted: {reason}.", { reason: String(r.reason) })
            : t("The safety copy could not be deleted.")), "err");
      }
      _uxSafetyCopiesLoad();
    }

    // Stop the run. The two halves are genuinely different, so the confirmation says
    // which one the user is about to get rather than implying an undo that does not
    // exist for an already-swapped backup.
    async function _uxImStop(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Stop this import? Any backup that has not yet been swapped in is abandoned completely — your corpus is untouched. A backup already merged stays merged (there is no undo); only the remaining work stops, and its re-index resumes later."))) return;
      btn.disabled = true;
      try { await api("/api/backup/import-queue/stop", { method: "POST" }); }
      catch (e) { toast(t("Could not stop the import:") + " " + (e.message || e), "err"); }
      btn.disabled = false;
      _uxImWatchQueue();
    }

    // Reattach to a run already in flight when the dialog opens -- the whole point of
    // moving the sequencing server-side (ruling 16).
    //
    // ONLY a RUNNING run is re-rendered (2026-09-26, I3; R1, Q201 = a). This used to
    // render ANY persisted run with items, so every reopen after an import -- and every
    // one after a restart -- redrew the previous run's header, stage rows, statements and
    // per-backup rows under the quiet "Last import" line that was meant to replace them.
    // A finished run gets the fresh page (_uxImFreshView): the line, plus only what is
    // still unfinished. Stage 4 is READ BEFORE anything renders (I1): the reopen used to
    // draw it from a cleared read and then never read it again.
    async function _uxImReattach() {
      let st = null;
      try { st = await api("/api/backup/import-queue/status"); } catch { return; }
      if (!st || !(st.items || []).length) return;
      await _uxImReadRx();
      const view = _uxImFreshView(st, _uxImRx);
      if (view.full) { _uxImRenderQueue(st); _uxImWatchQueue(); return; }
      // A chain still pointed at a finished run (or at the stage-4 watch of an earlier
      // opening) is superseded; a Verify in flight keeps its own.
      if (_uxImWatch && _uxImWatch !== "verify") _uxImStopChain();
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((s, vars) => s.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      _uxImRenderFresh(st, _uxImRx, t, tf);
      if (view.stage4 && !_uxImWatch) _uxImWatchReindex();
    }

    // The one quiet line an INTERRUPTED run keeps on a fresh page, and the same line in
    // the live header. Coloured text, not the toast box (I9).
    function _uxImInterruptedHtml(t) {
      return `<div style="color:var(--err)">${esc(t("This import was interrupted when the app stopped. It cannot resume (the passphrase is never stored) — start it again."))}</div>`;
    }

    // Row 832: beside that line, when a backup of the run may have been saved before the stop (see
    // _uxImLandingUnknownLine), it says so once, so "start it again" is not read as "everything was lost". "" otherwise,
    // and "" for a harness that does not load the helper.
    function _uxImLandingUnknownRunHtml(t, st) {
      if (typeof _uxImLandingUnknownLine !== "function") return "";
      const unknown = ((st && st.items) || []).map((it) => _uxImLandingUnknownLine(it, t)).find(Boolean) || "";
      return unknown ? `<div style="color:var(--warn)">${esc(unknown)}</div>` : "";
    }

    // Empty every surface of the run view, signatures included, so nothing a previous
    // opening drew can survive into this one (R1).
    function _uxImResetRunView() {
      for (const id of ["ux-imp-queue-note", "ux-imp-stages", "ux-imp-statements", "ux-imp-queue-rows"]) {
        const el = document.getElementById(id);
        if (el) { el.innerHTML = ""; delete el.dataset.sig; }
      }
      const box = document.getElementById("ux-imp-queue");
      if (box) box.style.display = "none";
      for (const id of ["ux-imp-stop", "ux-imp-bg"]) {
        const b = document.getElementById(id);
        if (b) b.style.display = "none";
      }
      _uxImLastStatus = null;
      _uxImView = null;
      if (typeof _uxImRenderHero === "function") _uxImRenderHero(null);
      if (typeof _uxImRenderFacts === "function") _uxImRenderFacts(null);
    }

    // The FRESH PAGE's run surfaces (see _uxImFreshView): nothing at all for a finished
    // run whose re-index is done, else the interrupted line and/or stage 4 alone.
    function _uxImRenderFresh(st, rx, t, tf) {
      const box = document.getElementById("ux-imp-queue");
      const note = document.getElementById("ux-imp-queue-note");
      const rows = document.getElementById("ux-imp-queue-rows");
      const stages = document.getElementById("ux-imp-stages");
      const stmts = document.getElementById("ux-imp-statements");
      if (!box) return;
      const view = _uxImFreshView(st, rx);
      _uxImLastStatus = st;
      _uxImView = "fresh";
      if (rows) _uxPruneRows(rows, []);
      if (!view.interrupted && !view.stage4 && !view.leftOut) { box.style.display = "none"; return; }
      box.style.display = "";
      if (note) {
        _uxPruneRows(note, ["body"]);
        const body = (view.leftOut ? _uxImLeftOutHtml(st, t, tf) : "")
          + (view.interrupted ? _uxImInterruptedHtml(t) + (typeof _uxImLandingUnknownRunHtml === "function" ? _uxImLandingUnknownRunHtml(t, st) : "") : "");
        _uxPatchRow(note, "body", body, body);
      }
      if (view.stage4) {
        _uxImRenderStages(st, rx, t, tf, "reindex");
        _uxImRenderStatements(st, rx, t, tf, "reindex");
      } else {
        if (stages) stages.innerHTML = "";
        if (stmts) { stmts.innerHTML = ""; delete stmts.dataset.sig; }
      }
    }

    // Leave the (modal) Import dialog while the import keeps running as background
    // jobs — the user asked to keep working meanwhile. The async _uxImRun above is not
    // aborted by closing the dialog, so the sequence continues and finishes; the task
    // manager shows every job (and pauses/resumes the pausable ones — folder + .eml;
    // a volume-corpus merge is atomic, so it runs to completion). A toast reports the
    // outcome. Since 2026-07-29 the SEQUENCING itself lives on the server, so this now
    // genuinely survives a reload: the whole run appears in the task manager as one
    // "Importing …" job, and reopening this dialog reattaches to it (_uxImReattach).
    function _uxImBackground() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const dlg = document.getElementById("ux-import");
      if (dlg && dlg.open) dlg.close();
      toast(t("Import continues in the background — watch it in the task manager."));
      if (typeof openTaskManager === "function") openTaskManager();
    }

    // Row 1556: the signing keys this run placed still encrypted, because the app held no passphrase: said in the import's own
    // result, with what stops meanwhile and what opens each, and not only in the saved report. A held or discarded backup
    // placed its keys too, so this does not ask how the item ended. Built when drawn, so a language switch re-words it.
    const _UX_KEYS_LOCKED = "Signing keys restored from this backup are still encrypted, because the app held no passphrase:";
    const _UX_KEY_OPENS = {
      "backup": "{name}: opens with the backup's passphrase",
      "corpus": "{name}: opens with the passphrase of the library in the backup",
      "backup and corpus": "{name}: opens with the passphrase given for both the backup and its library",
      "given": "{name}: opens with a passphrase given for this import",
    };
    const _UX_KEYS_LOCKED_EVIDENCE = "Until the evidence key is unlocked, backups and evidence bundles cannot be exported.";
    const _UX_KEYS_LOCKED_CUSTODY = "Until the custody key is unlocked, no new custody record can be signed; while automatic logging is " +
      "on, the records of newly collected articles wait in a queue.";
    const _UX_KEYS_LOCKED_MIXED = "The app uses one passphrase for all its signing keys, so only the keys that one opens can be used at a time.";
    const _UX_KEYS_LOCKED_WHO = "Once unlocked, this installation signs with the backup's keys, as the installation that made it; whoever has " +
      "that backup and its passphrase can sign with them too.";
    const _UX_KEYS_LOCKED_HOW = "To unlock them, set OO_KEY_PASSPHRASE to that passphrase and restart the app. Check it before you export " +
      "anything: the app also encrypts its other signing keys with it at their next use, so a mistyped one would lock them too. Keep " +
      "it set at every start.";
    // ``groups``: per backup of the run, its title and the report's ``still_encrypted`` rows. Each backup has its own passphrases,
    // so with several backups in the run each one's keys stand under its title.
    function _uxLockedKeyLines(groups, t) {
      const found = groups.map((g) => ({ title: g.title, keys: (Array.isArray(g.entries) ? g.entries : []).filter((e) => e && e.name)
        .map((e) => ({ name: String(e.name).replace(/\\/g, "/").split("/").pop(),
          role: Object.prototype.hasOwnProperty.call(_UX_KEY_OPENS, e.opened_with) ? e.opened_with : "given" })) }))
        .filter((g) => g.keys.length);
      if (!found.length) return [];
      const keys = found.flatMap((g) => g.keys);
      const has = (name) => keys.some((k) => k.name === name);
      const lines = found.flatMap((g) => [...(groups.length > 1 ? [String(g.title || "")] : []), t(_UX_KEYS_LOCKED),
        ...g.keys.map((k) => t(_UX_KEY_OPENS[k.role]).replace("{name}", () => k.name))]);
      if (has("evidence_ed25519.pem")) lines.push(t(_UX_KEYS_LOCKED_EVIDENCE));
      if (has("custody_ed25519.pem")) lines.push(t(_UX_KEYS_LOCKED_CUSTODY));
      if (found.length > 1 || new Set(keys.map((k) => k.role)).size > 1) lines.push(t(_UX_KEYS_LOCKED_MIXED));
      return lines.concat(t(_UX_KEYS_LOCKED_HOW), t(_UX_KEYS_LOCKED_WHO));
    }

    // Extra, honest post-import signals a merge-restore's REPORT carries beyond the
    // per-table plan (corpus-delta 2026-07-20) -- pulled out once so every call site
    // (a live run, the legacy-restore loop, and the recovered last-completed-run) feeds
    // the SAME shape into _renderImportSummary. `rep` is a run_restore() report dict;
    // absent/best-effort fields degrade to "no signal" (never a fabricated one).
    function _uxPlanExtras(rep) {
      const r = rep || {};
      const cal = ((r.side_files || {}).state || {})["calendar_feed_imports.json"];
      return {
        delta: r.corpus_delta || null,       // {before, after} cheap-counter snapshot
        reindexed: r.reindexed || null,      // {reindexed, failed} post-merge re-index
        events_added: (cal && cal.added) || 0,
        timings: r.timings || null,          // {stages, wall_s} -- Session A §4, "instrument first"
        // THE PRODUCER for the "still indexing" caveat below. The renderer read this
        // key from the moment the deferral shipped and NOTHING ever wrote it, so the
        // caveat could not render on any path -- a reader with no producer, which is
        // the honesty defect the deferral's own rationale calls "strictly worse" than
        // the wait it replaced. It belongs HERE rather than at the three push sites
        // precisely because this helper exists so every one of them feeds the same
        // shape; adding it at a call site would have fixed one path and left the others.
        reindex_deferred: r.reindex_deferred || null,
        locked_keys: ((r.side_files || {}).keys || {}).still_encrypted || null,  // row 1556
      };
    }

    // "How long did this take?" (§4 item 5, "render its existing timings in
    // the completion UI"): a real, measured number per stage, collapsed by
    // default (a full restore has 15+ named stages plus 14 merge-step and
    // several stage-A sub-entries — too many to show at a glance) with the
    // biggest few surfaced first, since THOSE are the evidence base for any
    // future "optimise the measured biggest stage" work. Never a projected/
    // estimated number anywhere here -- every value came straight off the
    // backend's own StageTimings report.
    function _uxStageLabel(name, t) {
      // The label frame (R2): the separator is the locale's, the step name is data.
      if (name.indexOf("merge_step:") === 0) return ooLabelText(t("merge step"), name.slice(11));
      if (name.indexOf("stage_a:") === 0) return ooLabelText(t("stage A"), name.slice(8).replace(/_/g, " "));
      return name.replace(/_/g, " ");
    }
    // A duration as a reader of THIS language writes it (2026-09-27 fix batch B18, R9),
    // the way _sizeText writes a size: the UNIT rides inside one keyed frame per shape
    // ("{n} s" is "{n} ثانية" in Arabic, "{n} 秒" in Chinese), so the locale decides the
    // word and its side; the whole figure rides in a FIRST STRONG ISOLATE (U+2068 ...
    // U+2069), so an Arabic line no longer draws "8.5 s" as "s 8.5"; and its spaces are
    // NO-BREAK, so a narrow cell cannot split the number from its unit. The numbers are
    // unchanged: the same rounding as before, Latin digits and a decimal point.
    function _uxDurIso(txt) {
      return "⁨" + String(txt).replace(/ /g, " ") + "⁩";
    }
    function _uxDurTf() {
      const TF = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      return TF;
    }
    function _uxFmtS(s) {
      const TF = _uxDurTf();
      const n = Number(s) || 0;
      return _uxDurIso(n < 1 ? TF("{n} ms", { n: Math.round(n * 1000) }) : TF("{n} s", { n: n.toFixed(1) }));
    }
    // A whole-run/whole-item duration, which for a real import is hours. _uxFmtS is
    // for STAGE times (sub-second to minutes) and prints "61585.0 s" here, which is a
    // number nobody can read. Kept separate rather than widened: the stage table's
    // format is load-bearing for comparing stages against each other.
    function _uxFmtDur(s) {
      // null/undefined FIRST and explicitly: Number(null) is 0 and isFinite(0) is
      // true, so the natural "keep the finite ones" guard turns a missing
      // measurement into a confident "0.0 s" -- a fabricated number exactly where
      // the payload was honest enough to send nothing (status() sets elapsed_s to
      // null for an item that never started). The recorded house trap.
      if (s === null || s === undefined || s === "") return "—";
      const n = Number(s);
      if (!isFinite(n) || n < 0) return "—";      // no measurement, never a fake 0
      const TF = _uxDurTf();
      if (n < 60) return _uxDurIso(TF("{n} s", { n: n.toFixed(n < 10 ? 1 : 0) }));
      if (n < 3600) return _uxDurIso(TF("{m} min {s} s", { m: Math.floor(n / 60), s: Math.round(n % 60) }));
      return _uxDurIso(TF("{h} h {m} min", { h: Math.floor(n / 3600), m: Math.round((n % 3600) / 60) }));
    }

    // Per-item outcome, kept in ONE place so the badge, the aggregate filter and the
    // run headline can never disagree about what "counted".
    const _UX_OUTCOME = {
      done:        { ok: true,  icon: "✓", label: "Imported",   col: "var(--ok, #4caf50)" },
      error:       { ok: false, icon: "✗", label: "Failed",     col: "var(--err, #d9534f)" },
      cancelled:   { ok: false, icon: "■", label: "Cancelled",  col: "var(--muted, #888)" },
      stopped:     { ok: false, icon: "■", label: "Stopped",    col: "var(--muted, #888)" },
      skipped:     { ok: false, icon: "–", label: "Skipped",    col: "var(--muted, #888)" },
      interrupted: { ok: false, icon: "!", label: "Interrupted", col: "var(--warn, #e0a800)" },
      // CHECKPOINT INTERVAL K. Both are `ok: false`, which is what keeps them OUT of
      // the aggregate: by the time a conclusion renders, an item still `staged` is
      // one whose group never reached a checkpoint, so it contributed nothing to the
      // corpus and its numbers must not sit behind a success headline.
      staged:      { ok: false, icon: "◐", label: "Merged, not saved", col: "var(--warn, #e0a800)" },
      discarded:   { ok: false, icon: "↺", label: "Discarded",  col: "var(--err, #d9534f)" },
    };
    function _uxOutcome(state) {
      // An ABSENT state is treated as counted: the recovered-last-run path
      // (_uxShowLastCompletedSummary) only ever reads a job whose own status was
      // already "done", so it carries no per-item state and must not be demoted.
      return state === undefined || state === null
        ? _UX_OUTCOME.done
        : (_UX_OUTCOME[state] || { ok: false, icon: "?", label: String(state), col: "var(--muted, #888)" });
    }

    // "Which backup brought what" — the multi-backup ask. One row per queued item,
    // in RUN ORDER (so it lines up with the progress list the user just watched),
    // each with its own article split, its own measured elapsed time and its own
    // outcome. Bars are scaled to the LARGEST item in the run, so the comparison is
    // between the backups actually present; the numbers are printed beside every bar,
    // so nothing rests on reading a width. An item that produced nothing gets no bar
    // rather than a minimum-width one -- a visible sliver would claim a contribution
    // it did not make.
    // The already-merged answer, in the server's own terms (R11): as WHICH batch and
    // WHEN, the date through the app's date formatter -- or, for an artifact already in
    // this run's unsaved working copy, that instead. Both values are isolated so an RTL
    // page cannot reorder them into the words around them.
    function _uxMergedLine(m, t, tf) {
      const iso = (x) => "⁨" + String(x) + "⁩";
      if (m.open_group) return t("Already merged earlier in this run, not yet saved — nothing new to import.");
      const when = m.at ? fmtDateTime(m.at) : "";
      if (m.batch != null && when) {
        return tf("Already merged as batch {batch} on {date} — nothing new to import.",
          { batch: iso(m.batch), date: iso(when) });
      }
      return t("Already merged — nothing new to import.");
    }
    function _uxPerItemView(rows, t, tf) {
      // One item that completed: the headline already IS its story. Row 857: one that did NOT complete keeps its row,
      // because the note above the totals says the rest "are listed with their outcome", and this is where they are.
      // (An item that never ran, still waiting or skipped as already there, has no outcome to list.)
      if (rows.length < 2 && !(rows.length === 1 && !_uxOutcome(rows[0].state).ok && rows[0].state !== "queued" && rows[0].state !== "skipped")) return "";
      const num = (n) => fmtNum(Number(n || 0), 0);
      const max = rows.reduce((m, r) => Math.max(m, r.total), 0);
      const body = rows.map((r) => {
        const oc = _uxOutcome(r.state);
        const pct = max > 0 ? (r.total / max) * 100 : 0;
        const seg = (v, col) => v > 0 ? `<span style="flex:${v};background:${col}"></span>` : "";
        // "nothing imported" is right for every state that MERGED nothing --
        // cancelled, stopped, skipped, failed. It is wrong for the two checkpoint
        // states, which merged something and then lost it before it was saved, so
        // those say what actually happened to them instead.
        const _lostIts = (r.state === "staged" || r.state === "discarded");
        // Row 832: and an item a restart left undecided says that, never "nothing imported" (its save may have landed).
        const _unknownIts = (typeof _uxImLandingUnknownLine === "function") ? _uxImLandingUnknownLine(r, t) : "";
        // Row 844: a large-data copy and a newsletters import write as they go (a file placed, a chunk of newsletters
        // committed, before the next), so one the app stopped under usually left part of itself behind, and the queue
        // holds no count for it. "nothing imported" is not known then: the row says its state, as the two above do.
        // Row 857: so does one stopped or paused part way (row 498): it says its state, with its figures when it holds any.
        const _partIts = (r.state === "interrupted" || r.state === "stopped") && (r.kind === "blobs" || r.kind === "newsletters");
        // Row 859: under the word "Interrupted", the advice for those two kinds (an item with an error keeps its error alone).
        const _againIts = (!r.error && !_unknownIts && typeof _uxImAgainSafeLine === "function") ? _uxImAgainSafeLine(r, t) : "";
        const bar = r.total > 0
          ? `<div style="width:${pct.toFixed(1)}%;min-width:2px;display:flex;height:10px;border-radius:5px;overflow:hidden">`
            + seg(r.new, "var(--accent, #4a90d9)") + seg(r.dup, "var(--muted-bg, #888)")
            + seg(r.conf, "var(--err, #d9534f)") + `</div>`
          : `<div class="muted" style="font-size:11px">${esc(
              (r.error && r.state !== "stopped") ? ooServerText(r.error).slice(0, 120)
                      : _unknownIts ? _unknownIts
                      : (!_lostIts && r.merged) ? _uxMergedLine(r.merged, t, tf)
                      : t((_lostIts || _partIts) ? _UX_IM_STATE_LABEL[r.state] : "nothing imported")
            )}</div>${_againIts ? `<div class="muted" style="font-size:11px">${esc(_againIts)}</div>` : ""}`;
        // Each count is ONE keyed frame chosen by number (R9): "1 200 imported" welded a
        // count to an English-ordered adjective, which read as "1 200 مستورد" -- a
        // singular adjective after a plural count -- and could agree with nothing.
        const cnt = [];
        if (r.total > 0) {
          if (r.kind === "blobs") {
            cnt.push(r.new === 1 ? tf("{n} file restored", { n: num(r.new) }) : tf("{n} files restored", { n: num(r.new) }));
            cnt.push(r.dup === 1 ? tf("{n} file skipped", { n: num(r.dup) }) : tf("{n} files skipped", { n: num(r.dup) }));
          } else if (r.kind === "newsletters") {
            cnt.push(r.new === 1 ? tf("{n} newsletter stored", { n: num(r.new) }) : tf("{n} newsletters stored", { n: num(r.new) }));
            cnt.push(r.dup === 1 ? tf("{n} newsletter already present", { n: num(r.dup) }) : tf("{n} newsletters already present", { n: num(r.dup) }));
          } else {
            cnt.push(r.new === 1 ? tf("{n} article imported", { n: num(r.new) }) : tf("{n} articles imported", { n: num(r.new) }));
            cnt.push(r.dup === 1 ? tf("{n} duplicate", { n: num(r.dup) }) : tf("{n} duplicates", { n: num(r.dup) }));
          }
          if (r.state === "stopped") cnt.unshift(t(_UX_IM_STATE_LABEL.stopped));   // a part-way row: its figures are not a finished item's
          if (r.conf) {
            cnt.push(r.conf === 1 ? tf("{n} conflict (your version kept)", { n: num(r.conf) })
              : tf("{n} conflicts (your version kept)", { n: num(r.conf) }));
          }
        }
        const counts = cnt.join(" · ");
        // The backup's folder name may WRAP and is ISOLATED (2026-09-26, I13/I12): kept on
        // one line it held this table 130-170 px wider than a 375 px dialog, clipping the
        // names at its edge; un-isolated, an RTL page reordered its digits around it.
        return `<tr>`
          + `<td style="padding:3px 8px 3px 0;overflow-wrap:anywhere"><span style="color:${oc.col}">${esc(oc.icon)}</span> <bdi>${esc(r.title)}</bdi></td>`
          + `<td style="padding:3px 8px;width:40%">${bar}</td>`
          + `<td style="padding:3px 8px;font-size:12px" class="muted">${esc(counts)}</td>`
          + `<td style="padding:3px 0;text-align:right;font-size:12px;white-space:nowrap" class="muted">${esc(_uxFmtDur(r.elapsed_s))}</td>`
          + `</tr>`;
      }).join("");
      return `<div style="margin-top:10px">`
        + `<div class="muted" style="font-size:12px;margin-bottom:2px">`
        + `${esc(t("What each backup brought"))}${rows.length > 1 ? ` <span style="opacity:.7">${esc(tf("(bars are relative to the largest of the {n} items)", { n: rows.length }))}</span>` : ""}</div>`
        // `ux-peritem` STACKS the four cells at phone width (W7, app.css): as a table the
        // name cell's `overflow-wrap:anywhere` let auto layout shrink it to ~3 characters
        // a line at 375 px while the bar kept its 40%.
        + `<table class="ux-peritem" style="width:100%;border-collapse:collapse">${body}</table></div>`;
    }
    function _uxTimingsView(timings, t, tf) {
      if (!timings || !timings.stages) return "";
      const entries = Object.entries(timings.stages);
      if (!entries.length) return "";
      const sorted = entries.slice().sort((a, b) => b[1] - a[1]);
      const top = sorted.slice(0, 6);
      const rows = top.map(([name, secs]) =>
        `<tr><td style="padding:1px 8px 1px 0">${esc(_uxStageLabel(name, t))}</td>`
        + `<td style="text-align:right;padding:1px 0" class="muted">${esc(_uxFmtS(secs))}</td></tr>`
      ).join("");
      const restCount = entries.length - top.length;
      const restNote = restCount > 0
        ? `<div class="muted" style="font-size:11px;margin-top:2px">${esc(tf("+ {n} more stages", { n: restCount }))}</div>`
        : "";
      return `<details style="margin-top:6px"><summary class="muted">`
        + `${esc(tf("How long did this take? ({wall})", { wall: _uxFmtS(timings.wall_s) }))}</summary>`
        + `<table style="width:100%;font-size:12px;margin-top:4px">${rows}</table>${restNote}</details>`;
    }

    // "How your corpus grew": a plain BEFORE -> AFTER table over the backend's cheap
    // counter snapshot (never a post-merge re-scan — merge.py's _corpus_snapshot is
    // COUNT/DISTINCT/MIN/MAX on indexed columns only). One row per dimension named
    // by the ruling; the date-range row shows the actual span rather than a bare
    // number since a day-count alone would hide what actually moved.
    function _uxCorpusDeltaView(before, after, t) {
      if (!before || !after) return "";
      const num = (n) => fmtNum(Number(n || 0), 0);
      // Each date is ONE unbreakable, left-to-right token (Y1, measured at 375 px): the
      // "before" cell broke INSIDE a date ("2023-01-" / "07 –"), and on an Arabic page the
      // bidi pass then moved each fragment's hyphen to the other end ("-2023-01"). The
      // range still wraps, at the dash, and the page direction orders its two ends.
      const fmtDate = (iso) => `<span dir="ltr" style="unicode-bidi:isolate;white-space:nowrap">${esc(iso ? String(iso).slice(0, 10) : "—")}</span>`;
      const dims = [
        [t("Articles"), before.articles, after.articles],
        [t("Sources"), before.sources, after.sources],
        [t("Languages"), before.languages, after.languages],
        [t("Countries"), before.countries, after.countries],
        [t("Keywords"), before.keywords, after.keywords],
      ];
      const rows = dims.map(([label, b, a]) => {
        const d = (a || 0) - (b || 0);
        // ISOLATED (W9): a leading "+" or "-" is a weak bidi character, so on an Arabic
        // page it resolved to the paragraph's direction and was drawn AFTER the number
        // ("2 400+"). The first-strong isolate keeps the sign on the number's left.
        const dTxt = _ltrIsolate(d === 0 ? "±0" : (d > 0 ? "+" + num(d) : num(d)));
        const dCol = d > 0 ? "var(--ok, #4caf50)" : (d < 0 ? "var(--err, #d9534f)" : "");
        return `<tr><td style="padding:2px 8px 2px 0">${esc(label)}</td>`
          + `<td style="text-align:right;padding:2px 8px" class="muted">${esc(num(b))}</td>`
          + `<td style="text-align:right;padding:2px 8px">${esc(num(a))}</td>`
          + `<td style="text-align:right;padding:2px 0"><b style="color:${dCol}">${esc(dTxt)}</b></td></tr>`;
      }).join("");
      const dateRow = `<tr><td style="padding:2px 8px 2px 0">${esc(t("Date range"))}</td>`
        + `<td style="text-align:right;padding:2px 8px" class="muted">${ooLtrIsolate(`${fmtDate(before.date_min)} – ${fmtDate(before.date_max)}`)}</td>`
        + `<td style="text-align:right;padding:2px 8px" colspan="2">${ooLtrIsolate(`${fmtDate(after.date_min)} – ${fmtDate(after.date_max)}`)}</td></tr>`;
      return `<div style="margin-top:8px">`
        + `<div class="muted" style="font-size:12px;margin-bottom:2px">${esc(t("How your corpus grew"))}</div>`
        + `<table style="width:100%;font-size:13px;border-collapse:collapse">`
        + `<thead><tr><th><span class="sr-only">${esc(t("Measure"))}</span></th><th style="text-align:right">${esc(t("Before"))}</th><th style="text-align:right">${esc(t("After"))}</th><th><span class="sr-only">${esc(t("Difference"))}</span></th></tr></thead>`
        + `<tbody>${rows}${dateRow}</tbody></table></div>`;
    }

    // Render "what was imported" as a prominent, honest success view (maintainer field
    // ask 2026-07-02: "a clear view of what was successfully imported…"). ROOT-CAUSED
    // 2026-07-20 (maintainer, after merging a 10 GB corpus: "4,855,433 imported… I'm
    // sure it doesn't contain 5 million articles"): the old headline summed EVERY
    // merged TABLE (articles, keyword mentions, links, dates, custody rows, …) under
    // the single unlabeled word "imported" — mentions alone outnumber articles by an
    // order of magnitude, so the row-sum read as an article count and was wrong.
    // REDESIGNED: (1) an ARTICLES-first headline (the user's own unit), plus a labeled
    // per-type breakdown — the old row-sum survives ONLY as an explicitly-labeled
    // "database records, all types" figure, never unlabeled again; (2) a CORPUS-DELTA
    // view (before -> after per dimension) from the backend's cheap-counter snapshot;
    // (3) an honest WORK-INDUCED queue — new sources to look over, articles still
    // awaiting indexing (real re-index failures, never fabricated), discovery
    // candidates added. (A source's QUALIFICATION status is not yet a built feature —
    // deliberately NOT claimed here; see the code comment on newSources below.) A
    // tally-only run (newsletters/large-data — no per-table plan) keeps its ORIGINAL
    // generic imported/deduplicated headline unchanged. Every count is a real backend
    // number; nothing here is fabricated.
    function _renderImportSummary(host, summaries, run) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, vars) => {
        let out = s;
        if (vars) out = out.replace(/\{(\w+)\}/g, (m, k) => (vars[k] === undefined || vars[k] === null) ? m : String(vars[k]));
        return out;
      });
      if (!summaries || !summaries.length) { host.innerHTML = ""; return; }

      // ARTICLES — the headline, in the user's own unit. plan.articles is the real
      // per-article tally; no OTHER plan table is ever added to it.
      let artNew = 0, artDup = 0, artConf = 0;
      // "database records, all types" (ruling 2026-07-20): the SAME cross-table
      // row-sum the old headline computed, kept ONLY as an explicitly-labeled
      // catch-all — never presented as an article count again.
      let allNew = 0, allDup = 0, allConf = 0;
      // Per-type labeled breakdown, the ruling's own list: sources · keywords ·
      // mentions · links · law docs · wiki pages · events · analyses.
      const perType = [
        { keys: ["sources"], label: t("Sources"), n: 0 },
        { keys: ["keywords"], label: t("Keywords"), n: 0 },
        { keys: ["keyword_mentions"], label: t("Keyword mentions"), n: 0 },
        { keys: ["article_links"], label: t("Links"), n: 0 },
        { keys: ["law_documents", "law_revisions"], label: t("Law docs"), n: 0 },
        { keys: ["wiki_pages", "wiki_revisions"], label: t("Wiki pages"), n: 0 },
        { keys: ["article_analyses"], label: t("Analyses"), n: 0 },
      ];
      // Fallback headline for a tally-only run (no plan at all — newsletters/large
      // data): reproduces the ORIGINAL generic imported/deduplicated stat, unchanged.
      let tallyNew = 0, tallyDup = 0;
      let newSources = 0, discoveryAdded = 0, eventsAdded = 0, unindexed = 0, deferredNew = false;
      // Source QUALIFICATION carried by this import (field ask 2026-08-10). Counts
      // only; `qualEngines` maps criteria version -> n, which is the "by which
      // engine" half — never inferred, only what the incoming stamp recorded.
      let qualGained = 0, disqGained = 0;
      const qualEngines = {};
      // "Already judged, kept" and "Backup disagreed" are SNAPSHOTS, one per item,
      // each read against the corpus as that item found it -- which the items before it
      // in the same run had already grown. A source carried by four backups was counted
      // four times, and a source the first backup introduced read as "already judged
      // here" by the second: a cumulative run summed 6,400 + 6,422 + 6,418 + 14 into
      // "kept: 19,254" over a 6,446-source corpus (2026-09-27 re-walk, I-1). So they are
      // collected per item and never added up; introduced/adopted and the engines above
      // ARE disjoint across items (a source lands once), and are summed as before.
      const qualSnaps = [];
      // Metadata a DUPLICATE article contributed (field question 2026-08-10). The
      // article was not stored again; only fields this corpus never had were filled.
      let metaEnriched = 0;
      const metaByColumn = {};
      let deltaBefore = null, deltaAfter = null;
      const extra = [];  // empty/errored newsletters, surfaced honestly
      const detail = [];
      let sawPlan = false;
      // One row per queued item, in run order, for the per-backup view -- built for
      // EVERY item including the ones that contributed nothing, because "this backup
      // failed" is the single most important thing a multi-backup conclusion can say.
      const perItem = [];
      for (const sm of summaries) {
        const counted = _uxOutcome(sm.state).ok;
        if (sm.plan) {
          const a = sm.plan.articles || {};
          perItem.push({
            title: sm.title, state: sm.state, error: sm.error, elapsed_s: sm.elapsed_s,
            kind: sm.kind, merged: sm.merged, discarded_cause: sm.discarded_cause,
            new: counted ? (a.new || 0) : 0, dup: counted ? (a.duplicate || 0) : 0,
            conf: counted ? (a.conflict || 0) : 0,
            total: counted ? ((a.new || 0) + (a.duplicate || 0) + (a.conflict || 0)) : 0,
          });
        } else {
          const tl0 = sm.tally || {};
          // Row 857: a newsletters import or a large-data copy stopped or paused part way kept what it wrote (row 498), so
          // its ROW shows its own figures. They stay out of the totals below, which cover only what completed.
          const rowCounted = counted || (sm.state === "stopped" && (sm.kind === "newsletters" || sm.kind === "blobs"));
          const nNew = rowCounted ? ((tl0.stored || 0) + (tl0.restored || 0)) : 0;
          const nDup = rowCounted ? ((tl0.duplicate || 0) + (tl0.skipped || 0)) : 0;
          perItem.push({
            title: sm.title, state: sm.state, error: sm.error, elapsed_s: sm.elapsed_s,
            kind: sm.kind, merged: sm.merged, discarded_cause: sm.discarded_cause,
            new: nNew, dup: nDup, conf: 0, total: nNew + nDup,
          });
        }
        // An item that failed, was cancelled, skipped or interrupted contributes
        // NOTHING to the aggregate. Its numbers are absent or partial by definition,
        // and folding them in would put a half-finished merge behind a "successful"
        // headline -- the defect this whole block exists to close.
        if (!counted) continue;
        if (sm.plan) {
          sawPlan = true;
          const p = sm.plan;
          const art = p.articles || {};
          artNew += art.new || 0; artDup += art.duplicate || 0; artConf += art.conflict || 0;
          for (const c of Object.values(p)) {
            if (c && typeof c === "object") {
              allNew += c.new || 0; allDup += c.duplicate || 0; allConf += c.conflict || 0;
            }
          }
          for (const row of perType) {
            for (const k of row.keys) { const c = p[k]; if (c) row.n += c.new || 0; }
          }
          // New sources: reported plainly (worth a look in Source Management). The
          // qualification lifecycle DOES exist now (Source.status + the admission gate
          // in select_sources), so the qualification block below states what this
          // import actually carried; this line stays the plain count of added sources,
          // qualified or not.
          newSources += (p.sources && p.sources.new) || 0;
          const pm = p._article_metadata;
          if (pm) {
            metaEnriched += pm.articles_enriched || 0;
            for (const [c, n] of Object.entries(pm.by_column || {})) {
              metaByColumn[c] = (metaByColumn[c] || 0) + (n || 0);
            }
          }
          const pq = p._source_qualification;
          if (pq) {
            qualGained += (pq.introduced_qualified || 0) + (pq.adopted_qualified || 0);
            disqGained += (pq.introduced_disqualified || 0) + (pq.adopted_disqualified || 0);
            qualSnaps.push(pq);
            for (const [eng, n] of Object.entries(pq.engines || {})) {
              qualEngines[eng] = (qualEngines[eng] || 0) + (n || 0);
            }
          }
          discoveryAdded += (p.source_candidates && p.source_candidates.new) || 0;
          detail.push({ title: sm.title, pq: pq || null, body:
            (sm.merged ? `<div class="hint">${esc(_uxMergedLine(sm.merged, t, tf))}</div>` : "")
            + _v2PlanTable(p) + _uxTimingsView(sm.timings, t, tf) });

          if (sm.events_added) eventsAdded += sm.events_added;
          // Real re-index failures only — reindex_imported_articles ran (or was
          // skipped entirely; either way the true count of never-reindexed imported
          // articles is knowable, never guessed).
          //
          // A DEFERRED re-index is not a failure (2026-09-26 leftovers, Y4). This used to
          // add every NEW article of an item whose re-index did not run in-line, so the
          // line said "4,800 Articles awaiting indexing" whatever the corpus's real backlog
          // was -- an article already carrying current-engine rows is not owed, and an
          // earlier import's backlog is owed too. Those items are counted below from the
          // backlog the SERVER measured, never from the plan.
          if (sm.reindexed) unindexed += sm.reindexed.failed || 0;
          else if (art.new) deferredNew = true;
          if (sm.delta && sm.delta.before && sm.delta.after) {
            if (!deltaBefore) deltaBefore = sm.delta.before;
            deltaAfter = sm.delta.after;
          }
        } else {
          const tl = sm.tally || {};
          tallyNew += (tl.stored || 0) + (tl.restored || 0);
          tallyDup += (tl.duplicate || 0) + (tl.skipped || 0);
          if (tl.empty) {
            extra.push(tl.empty === 1 ? tf("{n} newsletter empty", { n: fmtNum(tl.empty, 0) })
              : tf("{n} newsletters empty", { n: fmtNum(tl.empty, 0) }));
          }
          if (tl.errors) {
            extra.push(tl.errors === 1 ? tf("{n} error", { n: fmtNum(tl.errors, 0) })
              : tf("{n} errors", { n: fmtNum(tl.errors, 0) }));
          }
          detail.push({ title: sm.title, body: `<div class="hint">${(sm.lines || []).map(esc).join(" · ")}</div>` });
        }
      }
      if (eventsAdded) perType.push({ keys: [], label: t("Events"), n: eventsAdded });

      const num = (n) => fmtNum(Number(n || 0), 0);
      const seg = (v, col) => v > 0 ? `<span style="flex:${v};background:${col}"></span>` : "";
      const stat = (n, label, col) =>
        `<div style="text-align:center;min-width:88px"><div style="font-size:22px;font-weight:700;color:${col}">${esc(num(n))}</div>`
        + `<div class="muted" style="font-size:12px">${esc(label)}</div></div>`;

      // The cross-table row-sum stays LABELLED but moves to the hover (R68, 2026-09-29):
      // beside the per-type counts it read as one more headline figure, the largest on
      // the line, for a total no reader asks for first. One number per fact on the line;
      // the catch-all in the #oo-tip bubble of the "Articles" caption it sits under.
      const catchAll = allNew ? ooLabelText(t("database records, all types"), num(allNew)) : "";
      let headline, bar;
      if (sawPlan) {
        // HEADLINE: articles, in the user's own unit — never a cross-table row-sum.
        const artTotal = artNew + artDup + artConf;
        bar = artTotal > 0
          ? `<div style="display:flex;height:12px;border-radius:6px;overflow:hidden;margin:8px 0 4px">`
            + seg(artNew, "var(--accent, #4a90d9)") + seg(artDup, "var(--muted-bg, #888)")
            + seg(artConf, "var(--err, #d9534f)") + `</div>`
          : "";
        headline =
          `<div class="muted" style="font-size:12px"${catchAll ? ` title="${esc(catchAll)}"` : ""}>${esc(t("Articles"))}</div>`
          + `<div style="display:flex;gap:16px;flex-wrap:wrap;margin-top:2px">`
          + stat(artNew, t("imported"), "var(--accent, #4a90d9)")
          + stat(artDup, t("deduplicated"), "")
          + (artConf ? stat(artConf, t("conflicts (your version kept)"), "var(--err, #d9534f)") : "")
          + `</div>`;
      } else {
        // No per-table plan at all (newsletters/large-data only) — the ORIGINAL
        // generic stat, unchanged.
        const tallyTotal = tallyNew + tallyDup;
        bar = tallyTotal > 0
          ? `<div style="display:flex;height:12px;border-radius:6px;overflow:hidden;margin:8px 0 4px">`
            + seg(tallyNew, "var(--accent, #4a90d9)") + seg(tallyDup, "var(--muted-bg, #888)") + `</div>`
          : "";
        headline = `<div style="display:flex;gap:16px;flex-wrap:wrap;margin-top:6px">`
          + stat(tallyNew, t("imported"), "var(--accent, #4a90d9)")
          + stat(tallyDup, t("deduplicated"), "")
          + `</div>`;
      }

      // label: value through the shared frame (R14), the house style the qualification
      // block below already states the reason for: an interpolated count cannot agree,
      // and "8 Sources" welded a count to a capitalised English noun.
      const typeLabels = perType.filter((r) => r.n > 0).map((r) => ooLabelText(r.label, num(r.n)));
      const typeBlock = typeLabels.length
        ? `<div class="muted" style="font-size:12px;margin-top:4px">${esc(typeLabels.join(" · "))}</div>`
        : "";

      // Positive-but-honest framing (ruling: "imports should give positive
      // feedback" — the delta IS the good news, no fabricated praise).
      // The frame names only what grew (2026-09-28 walk): "from 0 new sources spanning 0
      // new languages" read as a finding about the import rather than an absence, and an
      // import that added no article at all has no growth to announce -- its headline
      // already says "0 imported" beside what was deduplicated.
      const grow = (deltaBefore && deltaAfter) ? {
        articles: Math.max(0, deltaAfter.articles - deltaBefore.articles),
        sources: Math.max(0, deltaAfter.sources - deltaBefore.sources),
        languages: Math.max(0, deltaAfter.languages - deltaBefore.languages),
      } : null;
      const growFrame = !grow || !grow.articles ? null
        : grow.languages ? "Your corpus grew by {articles} articles from {sources} new sources spanning {languages} new languages."
        : grow.sources ? "Your corpus grew by {articles} articles from {sources} new sources."
        : "Your corpus grew by {articles} articles.";
      const growLine = growFrame
        ? `<div style="margin-top:6px">${esc(tf(growFrame, {
            articles: num(grow.articles), sources: num(grow.sources), languages: num(grow.languages),
          }))}</div>`
        : "";
      const deltaView = _uxCorpusDeltaView(deltaBefore, deltaAfter, t);

      // THE BACKLOG, ONE READING, read once for the two lines that state it (the
      // "still indexing" caveat and "Articles awaiting indexing" below), so they cannot
      // print two different numbers. The items' hand-off snapshots come first, by I6's
      // rule (the LATEST, never a sum -- see the caveat). A run whose items carry none
      // (every backup held for a checkpoint) falls back to the re-index job's own read,
      // which the queue's terminal tick takes just before rendering (`run.rx`).
      const _rxd = summaries.map((s2) => (s2 && s2.report && s2.report.reindex_deferred) || s2.reindex_deferred)
        .filter(Boolean);
      const _live = (run && run.rx) ? (run.rx.backlog || { available: false }) : null;
      const _bk = _rxd.length
        ? _rxd[_rxd.length - 1]
        : ((deferredNew && _live)
            ? { articles_pending: _live.available === false ? null : _live.articles_pending }
            : null);
      const _bkUnreadable = !!_bk && typeof _bk.articles_pending !== "number";

      // WORK INDUCED: stated honestly, only when there is actually something queued.
      const queueLines = [];
      if (newSources > 0) queueLines.push(ooLabelText(t("New sources"), num(newSources)));
      // Awaiting indexing: an in-line re-index's real FAILURES only. A DEFERRED re-index's
      // backlog is not printed here (R68, 2026-09-29): a summary is drawn once, so its
      // figure froze at the hand-off while the Indexing row above kept counting down, and
      // two numbers for one fact read as a contradiction. The caveat below says indexing
      // continues; the live row carries the count.
      const awaiting = deferredNew ? null : unindexed;
      if (awaiting != null && awaiting > 0) queueLines.push(ooLabelText(t("Articles awaiting indexing"), num(awaiting)));
      if (discoveryAdded > 0) queueLines.push(ooLabelText(t("Discovery candidates"), num(discoveryAdded)));
      // SOURCE QUALIFICATION carried by this import (field ask 2026-08-10: "display the
      // amount of qualified sources imported"). Rendered only when the import actually
      // carried a verdict — a run that carried none says nothing rather than "0", which
      // would read as a finding about the backup instead of an absence of data.
      // Every line is label:value rather than a sentence with the count inside it —
      // an interpolated count cannot conjugate, and this app has no CLDR plural rules,
      // so a "{n} sources were ..." frame is wrong in most of the twelve locales.
      let qualBlock = "";
      // Local-wins, stated rather than left to be inferred from numbers that do not add
      // up: a verdict this machine reached itself is never overwritten. ONE item's
      // snapshot is the run's; with several, each stays in its own backup's detail below
      // and the aggregate says why it shows none (I-1).
      const keptLines = (pq) => {
        const out = [];
        if (pq && pq.local_verdict_kept) out.push(tf("Already judged, kept: {n}", { n: num(pq.local_verdict_kept) }));
        if (pq && pq.local_verdict_disagreed) out.push(tf("Backup disagreed, existing verdict kept: {n}", { n: num(pq.local_verdict_disagreed) }));
        return out;
      };
      const qualPerBackup = !!(qualGained || disqGained) && qualSnaps.length > 1;
      if (qualGained || disqGained) {
        const lead = [];
        if (qualGained) lead.push(tf("Qualified sources added: {n}", { n: num(qualGained) }));
        if (disqGained) lead.push(tf("Arrived disqualified: {n}", { n: num(disqGained) }));
        const sub = [];
        if (!qualPerBackup) sub.push(...keptLines(qualSnaps[0]));
        else if (qualSnaps.some((pq) => keptLines(pq).length)) {
          sub.push(t("Sources already judged are counted per backup, below: the backups of one run overlap, so those counts are not added up."));
        }
        const engNames = Object.keys(qualEngines);
        if (engNames.length) {
          // "unrecorded" is the merge's SENTINEL for a verdict that carried no criteria
          // version (merge.py _qualification_tally), not an engine's name: worded, where
          // a real version (v1, ...) stays data (2026-09-27 re-walk, I-2).
          sub.push(tf("Judged by: {engines}", {
            engines: engNames.map((e) => `${e === "unrecorded" ? t("engine not recorded") : e} (${num(qualEngines[e])})`).join(", "),
          }));
        }
        qualBlock =
          `<div style="margin-top:8px"><div style="font-size:13px">`
          + esc("✓ " + lead.join(" · ")) + `</div>`
          + (sub.length
              ? `<div class="muted" style="font-size:12px">${esc(sub.join(" · "))}</div>`
              : "")
          + `</div>`;
      }

      // Only when something was actually filled: a run that gained nothing says nothing,
      // rather than showing a 0 that reads as a finding about the backup.
      let metaBlock = "";
      if (metaEnriched) {
        const cols = Object.keys(metaByColumn).sort()
          .map((c) => `${c} (${num(metaByColumn[c])})`).join(", ");
        metaBlock =
          `<div style="margin-top:8px"><div style="font-size:13px">`
          + esc("\u2713 " + tf("Existing articles that gained metadata: {n}", { n: num(metaEnriched) }))
          + `</div>`
          + (cols ? `<div class="muted" style="font-size:12px">${esc(tf("Fields filled: {fields}", { fields: cols }))}</div>` : "")
          + `</div>`;
      }

      const queueBlock = queueLines.length
        ? `<div class="muted" style="font-size:12px;margin-top:6px">${queueLines.map(esc).join(" · ")}</div>`
        : "";

      const extraLine = extra.length
        ? `<div class="muted" style="font-size:12px;margin-top:4px">${esc(extra.join(" · "))}</div>` : "";
      // THE 375 px OVERFLOW (the 2026-09-26 leftovers, Y1). Measured in Chromium: the
      // result block held the dialog 26-28 px wider than its content box, and hiding
      // the rows one at a time put it HERE, not in "How your corpus grew" (whose date
      // range fits): each summary is the backup's folder name, one unbreakable token
      // ("202609261808_OpenOmniscience_Backup_2") 59 px wider than the summary, and an
      // opened body -- the plan table, whose conflict samples are unbroken JSON -- took
      // the dialog to 428 px. So the name may wrap and is isolated, as the per-backup
      // table's already is (I13/I12), and the body scrolls inside its own box.
      // Each backup's own qualification snapshot, when several were not added up (I-1).
      const detailQual = (d) => {
        const lines = qualPerBackup ? keptLines(d.pq) : [];
        return lines.length ? `<div class="hint">${esc(lines.join(" · "))}</div>` : "";
      };
      const detailBlocks = detail.map((d) =>
        `<details style="margin-top:6px"><summary class="muted" style="overflow-wrap:anywhere"><bdi>${esc(d.title)}</bdi></summary>`
        + `<div style="overflow-x:auto">${detailQual(d)}${d.body}</div></details>`).join("");

      // OUTCOME-AWARE HEADER. This was hardcoded "✓ Import successful", so a run in
      // which two of six backups failed announced itself exactly like a clean one.
      // The verdict is derived from the ITEMS (the run state agrees, but the items
      // are what the numbers came from, so they are the honest source), and the
      // n-of-m line is stated whenever more than one thing was queued.
      const failed = perItem.filter((r) => !_uxOutcome(r.state).ok);
      const okCount = perItem.length - failed.length;
      const allOk = failed.length === 0;
      const stoppedOnly = !allOk && failed.every((r) => r.state === "cancelled" || r.state === "stopped" || r.state === "skipped");
      // R779: a restore that left something out because of a link is never called a success.
      // R873: a backup's corpus segment that was not restored makes the import incomplete too.
      const _segRep = (s2) => {
        const r = s2 && (s2.report || s2);
        return (r && r.corpus_segments && typeof r.corpus_segments === "object") ? r.corpus_segments : null;
      };
      const incompleteRun = summaries.some((s2) => s2 && (s2.incomplete || (_segRep(s2) && _segRep(s2).complete === false)));
      // Row 1231: backups left out at the start (their passphrase does not open them) are not items, so they are counted here.
      const leftOut = (run && Number(run.left_out) > 0) ? Number(run.left_out) : 0;
      const head = (allOk && incompleteRun)
        ? { icon: "⚠", text: t("Import incomplete — some files were not restored"), col: "var(--warn, #e0a800)" }
        : (allOk && leftOut)
        ? { icon: "⚠", text: t("Import finished, some backups left out"), col: "var(--warn, #e0a800)" }
        : allOk
        ? { icon: "✓", text: t("Import successful"), col: "var(--ok, #4caf50)" }
        : (stoppedOnly
            ? { icon: "■", text: t("Import stopped — not everything was imported"), col: "var(--muted, #888)" }
            : { icon: "⚠", text: t("Import finished with errors"), col: "var(--warn, #e0a800)" });
      const countLine = (perItem.length + leftOut) > 1
        ? `<div class="muted" style="font-size:12px;margin-top:2px">`
          + esc(tf("{done} of {total} backups imported", { done: okCount, total: perItem.length + leftOut }))
          + (run && run.elapsed_s != null ? ` · ${esc(tf("{d} in total", { d: _uxFmtDur(run.elapsed_s) }))}` : "")
          + `</div>`
        : "";
      // Only the counted items are behind the aggregate, so say so rather than
      // letting the totals imply the whole queue succeeded.
      const excludedNote = failed.length
        ? `<div class="muted" style="font-size:12px;margin-top:4px">`
          + esc(tf("The totals below cover the {n} that completed; the rest are listed with their outcome.", { n: okCount }))
          + `</div>`
        : "";

      // COMMITTED vs STAGED, at the end of the run (the checkpoint-interval ask).
      // A conclusion that still shows staged or discarded items is a run that ended
      // before its last group reached a checkpoint, so the honest sentence is about
      // work that was DONE and then thrown away — the durability half of K, named
      // where it was paid. Rendered only when there is something to name; at K = 1
      // there never is.
      const stagedRows = perItem.filter((r) => r.state === "staged");
      const discardedRows = perItem.filter((r) => r.state === "discarded");
      const lostLines = [];
      if (discardedRows.length) {
        lostLines.push(tf(
          "Discarded, not in your corpus: {n} — the shared working copy was never saved. Import them again.",
          { n: discardedRows.length }
        ));
      }
      if (stagedRows.length) {
        lostLines.push(tf(
          "Merged but never saved: {n}. Import them again.",
          { n: stagedRows.length }
        ));
      }
      const checkpointNote = lostLines.length
        ? `<div class="card-caveat" style="margin-top:6px">${lostLines.map(esc).join("<br>")}</div>`
        : "";

      // R873 / R887: the backup's corpus segment files. Counts are the restore's own measurements (what it left out or
      // could not read), never the manifest's figures; a pending-delete list it could not read is said, never guessed.
      const segLines = [];
      let segK = 0, segN = 0, segUnread = 0, segUnchecked = false, segUnlisted = false;
      for (const s2 of summaries) {
        if (!_uxOutcome(s2.state).ok) continue;
        const sr = _segRep(s2);
        if (!sr) continue;
        const lp = sr.left_for_pending_delete || {};
        segK += Number(lp.articles) || 0;
        segN += Number(lp.sources) || 0;
        segUnread += (Array.isArray(sr.unread) ? sr.unread.length : 0) + (Array.isArray(sr.not_in_backup) ? sr.not_in_backup.length : 0);
        if (sr.pending_deletes_checked === false) segUnchecked = true;
        if (sr.registry_read === false) segUnlisted = true;
      }
      if (segN > 0) {
        segLines.push(tf("Articles left out, as the delete asked: {k} (from sources that were being deleted when the backup was made: {n}).",
          { k: fmtNum(segK, 0), n: fmtNum(segN, 0) }));
      }
      if (segUnchecked) {
        segLines.push(t("The backup's pending source deletions could not be checked: articles of a source that was being deleted may have been restored."));
      }
      if (segUnlisted) {
        segLines.push(t("The backup could not list the parts of its corpus: it may not hold every article."));
      }
      if (segUnread > 0) {
        segLines.push(tf("Parts of the corpus in the backup that were not restored: {n}. The import is incomplete.", { n: fmtNum(segUnread, 0) }));
      }
      const segmentNote = segLines.length
        ? `<div class="card-caveat" style="margin-top:6px">${segLines.map(esc).join("<br>")}</div>`
        : "";

      // STILL INDEXING (2026-08-03). The import no longer blocks on the re-index, so
      // "import finished" no longer means "fully indexed" -- those articles carry no
      // keywords yet and are absent from analytics. Deferring it SILENTLY would trade a
      // visible three-hour wait for an invisible incomplete corpus, which is strictly
      // worse, so the deferral is stated here with its real count. An unreadable backlog
      // says so rather than showing 0: "could not read" and "nothing pending" must never
      // look alike.
      let indexingLine = "";
      // A MEASURED zero is nothing still to index (Y4): a re-import whose every article was
      // already here read "Indexing continues in the background: 0 article(s) still to
      // index", a caveat about work that does not exist. An unreadable reading still says so.
      if (_bk && (_bkUnreadable || _bk.articles_pending > 0)) {
        // THE LATEST READING, never a sum (2026-09-26, I6). Each item's
        // `articles_pending` is the WHOLE corpus backlog at the moment that item
        // committed (volume_job.hand_off_reindex reads reindex_backlog()), so the
        // second snapshot already contains the first: a four-backup, 4,800-article
        // import summed 3,600 + 4,800 into "8,400 still to index". Inside one run the
        // drain waits for the run's window to close, so the last readable snapshot is
        // the backlog the run ended with. An unreadable LAST snapshot says so: an earlier
        // readable one is a stale undercount, and printing it as current would be the same
        // wrong number in the other direction.
        //
        // NO NUMBER (R68, 2026-09-29): the summary is drawn once, so any count here froze
        // at the moment the run ended while the Indexing row above went on counting. The
        // sentence keeps what being un-indexed costs; the live row keeps the figure.
        const body = t("Indexing continues in the background. Until it finishes, the articles it has not reached carry no keywords and are absent from analytics.");
        indexingLine =
          `<div class="card-caveat" style="margin-top:6px">${esc(body)}</div>`;
      }

      // What a large-data restore REFUSED (bytes that did not match the checksum the
      // backup recorded) and what it could not check. Same treatment as the indexing
      // caveat above and for the same reason: the summary is the artifact an operator
      // reads afterwards, and a restore that discarded three rotted files is not a
      // clean one. Built from the summaries' own `caveat` arrays, so a producer that
      // has nothing to say adds nothing.
      const _refusals = summaries.flatMap((s2) => (s2 && s2.caveat) || [])
        .concat(_uxLockedKeyLines(summaries.map((s2) => ({ title: s2 && s2.title, entries: s2 && s2.locked_keys })), t));
      const refusalLine = _refusals.length
        ? `<div class="card-caveat" style="margin-top:6px">${_refusals.map(esc).join("<br>")}</div>` : "";

      const notHeld = perItem.some((r) => r.kind === "corpus" && _uxOutcome(r.state).ok)
        ? _notInBackupHtml("An import does not bring these eight things, because a backup does not hold them. They are in the data folder of the app that made the backup:", t) : "";   // row 1751

      host.innerHTML =
        `<div class="card" style="margin-top:8px;padding:12px;border-left:3px solid ${head.col}">`
        + `<div style="font-weight:700;font-size:15px">${esc(head.icon)} ${esc(head.text)}</div>`
        + countLine + excludedNote + checkpointNote + segmentNote
        + growLine + headline + bar + typeBlock + extraLine + qualBlock + metaBlock + indexingLine + refusalLine + queueBlock
        + _uxPerItemView(perItem, t, tf)
        + deltaView
        + `<div class="muted" style="font-size:12px;margin-top:6px">${esc(t("Additive restore: nothing in your corpus was replaced or deleted. Duplicates were skipped."))}</div>`
        + notHeld
        + `<div style="margin-top:8px"><div class="muted" style="font-size:12px;margin-bottom:2px">${esc(t("Details by source"))}</div>${detailBlocks}</div>`
        + `</div>`;
    }

    // The old large-data folder panel is gone (W2, then R1): folderBackupPlan,
    // folderBackupStart, folderRestoreStart, folderBackupAction and their poller
    // (_fbStartPoll / _fbRefresh) drew into `#fb-*` elements that are in no page, and no
    // button, palette entry or handler reached any of them. The unified export and import
    // dialogs drive the same /api/backup/folder engine; _fbRefusalLines below is still
    // theirs.

    // The volume-set panel is gone too (row 1056, audit 0.7 D4-5): volBackupStart, volBackupCancel, volRestoreStart
    // and their poller (_volStartPoll / _volRefresh) read `#vb-*` elements that are in no page, and nothing reached
    // them. Their three routes are listed in configs/routes_without_ui.tsv with what serves them now: the export
    // dialog's one job builds the volume set, the Import queue restores it.

    // What a folder RESTORE turned away, and what it could not check. The restore
    // hashes every file as it streams and discards a member whose bytes do not match
    // the checksum the backup recorded when it wrote them -- before it reaches the
    // live data directory. That refusal is only honest end to end if the operator is
    // TOLD: a run that silently dropped three rotted dumps and reported "Done." reads
    // as a complete restore, and the missing files surface later as a mystery.
    // Returns [] when there is nothing to say, so a clean restore renders unchanged.
    // Label:value, never an interpolated sentence -- a count cannot conjugate, and
    // Russian has three plural forms to Arabic's six.
    // R787: what happened to the large files an artifact carries. Hugging Face models the person did
    // not tick stayed in the artifact (said, never called restored); a cache folder here that could not
    // take them, or any member refused or missing, makes the restore incomplete.
    function _uxImArtifactFileLines(fm, t) {
      const out = { lines: [], incomplete: false };
      if (!fm || typeof fm !== "object") return out;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, vars) => s2.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      const tgtWhy = (fm.refused_targets || {}).hf_models;
      if (tgtWhy) {
        out.lines.push(ooLabelText(t("Restore incomplete — the Hugging Face model cache was not restored"), _hfTargetWhy(tgtWhy, t)));
      }
      // Ollama models: why they were not (all) written, one whole sentence each; and where they went when that is not the
      // folder an Ollama that runs as a service of the computer reads.
      const modelsWhy = (fm.refused_targets || {}).models;
      if (modelsWhy) {
        out.lines.push(({
          "not-writable": t("Restore incomplete — Ollama models not restored, or not all of them, because this app cannot write to their folder"),
          "no-space": t("Restore incomplete — Ollama models not restored, or not all of them, because the disk is full"),
        })[modelsWhy] || t("Restore incomplete — Ollama models not restored, or not all of them, because their folder could not be used"));
        out.incomplete = true;
      }
      if (fm.models_beside_another) out.lines.push(t("The Ollama models were put into the app's own model folder (models/ollama in your data folder). This app cannot write to another folder of Ollama models on this computer: if your Ollama does not list the restored models, it reads that other folder. To use them, let the app run Ollama itself (Settings → AI)."));
      const sameName = fm.models_same_name || 0;
      if (sameName) {
        const names = (fm.models_same_name_list || []).slice(0, 6).map((r) => `${r.category}/${r.rel}`);
        const hidden = sameName - names.length;
        out.lines.push(ooLabelText(t("That other folder has a different model of the same name. Both are kept, and the one you get depends on the folder your Ollama reads"),
          fmtNum(sameName, 0) + (names.length ? " — " + names.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "")));
      }
      const left = fm.hf_not_chosen || 0;
      if (left) {
        out.lines.push(left === 1
          ? tf("Not restored, because it was not ticked: {n} Hugging Face model file stays in this backup", { n: fmtNum(left, 0) })
          : tf("Not restored, because they were not ticked: {n} Hugging Face model files stay in this backup", { n: fmtNum(left, 0) }));
      }
      // Row 607 (R899): model-cache files left out for their format, named from the refused list.
      const fmtN = fm.refused_format_total || 0;
      if (fmtN) {
        const names = (fm.refused || []).filter((r) => String(r.why || "").startsWith("model file format"))
          .slice(0, 6).map((r) => `${r.category}/${r.rel}`);
        const hidden = fmtN - names.length;
        out.lines.push(ooLabelText(t("Restore incomplete — Hugging Face model files in a format a restore never places (only safetensors, GGUF and text files are restored)"),
          fmtNum(fmtN, 0) + (names.length ? " — " + names.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "")));
        out.incomplete = true;
      }
      // Row 615: a weight file in a format that carries no code is still only checked for that format, never for what it holds.
      const wN = fm.hf_weights_restored || 0;
      if (wN) out.lines.push(ooLabelText(t("Model weight files (safetensors, GGUF) restored from the backup; contents not checked beyond format"), fmtNum(wN, 0)));
      // Row 613 (R904): members whose place lay inside another category's live folder. Never placed; named.
      const overlapN = fm.refused_overlap_total || 0;
      if (overlapN) {
        const names = (fm.refused || []).filter((r) => String(r.why || "").startsWith("inside the "))
          .slice(0, 6).map((r) => `${r.category}/${r.rel}`);
        const hidden = overlapN - names.length;
        out.lines.push(ooLabelText(t("Restore incomplete — files that would have landed inside another kind of data's folder (two of your data folders overlap), never placed there"),
          fmtNum(overlapN, 0) + (names.length ? " — " + names.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "")));
        out.incomplete = true;
      }
      // Row 621: members not of their category's own shape, and members whose place lay in a reserved folder.
      for (const [n, prefix, label] of [
        [fm.refused_shape_total || 0, "not a file this kind of data has", t("Restore incomplete — files whose names are not ones the app writes for that kind of data, never placed")],
        [fm.refused_reserved_total || 0, "inside a reserved folder", t("Restore incomplete — files that would have landed in a folder other programs run code from (the Hugging Face home outside its model cache, or the vLLM install), never placed there")],
        [fm.refused_closed_total || 0, "perhaps in a closed model folder", t("Restore incomplete — models not restored, because a model of that name may already be in a folder of Ollama's models on this computer that this app is not allowed to open")],
      ]) {
        if (!n) continue;
        const names = (fm.refused || []).filter((r) => String(r.why || "").startsWith(prefix))
          .slice(0, 6).map((r) => `${r.category}/${r.rel}`);
        const hidden = n - names.length;
        out.lines.push(ooLabelText(label,
          fmtNum(n, 0) + (names.length ? " — " + names.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "")));
        out.incomplete = true;
      }
      if (fm.error) {
        out.lines.push(t("The corpus was restored; putting the large files this backup carries back in place did not work."));
        out.incomplete = true;
      }
      if (fm.incomplete || tgtWhy) out.incomplete = true;
      return out;
    }
    function _fbRefusalLines(p) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, vars) => {
        let out = s2;
        if (vars) out = out.replace(/\{(\w+)\}/g, (m, k) => (vars[k] === undefined || vars[k] === null) ? m : String(vars[k]));
        return out;
      });
      const lines = [];
      const refused = p.corrupt_refused || 0;
      if (refused) {
        // The NAMES are the actionable half -- they are what the operator re-downloads
        // -- so they ride the line as data, bounded, with the remainder stated rather
        // than silently cut. The backend caps the named list at 200; this shows a few.
        const named = (p.corrupt || []).slice(0, 6)
          .map((c) => `${c.category}/${c.rel}`);
        const hidden = refused - named.length;
        const tail = named.length
          ? " — " + named.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "")
          : "";
        // The locale's own separator (ooLabelText, R2): a colon welded here was the
        // English one in every language, and the count goes through fmtNum like every
        // other figure the app prints.
        lines.push(ooLabelText(t("Refused — bytes did not match the checksum this backup recorded, so they were NOT restored"),
          fmtNum(refused, 0) + tail));
      }
      // R779: a category folder that is a LINK was not restored at all, so the restore is
      // incomplete. The category is a fixed folder name, never a path; the remedy rides along.
      const linkedCats = (p.refused_categories || []).map((c) => String(c));
      // R784: the Hugging Face model cache folder on THIS computer could not take the restore; one
      // fixed reason, said in the person's language. Nothing of that category was restored.
      const tgtWhy = (p.refused_targets || {}).hf_models;
      if (tgtWhy) {
        lines.push(ooLabelText(t("Restore incomplete — the Hugging Face model cache was not restored"), _hfTargetWhy(tgtWhy, t)));
      }
      // Ollama models: why they were not (all) written, one whole sentence each; and where they went when that is not the
      // folder an Ollama that runs as a service of the computer reads.
      const modelsWhy = (p.refused_targets || {}).models;
      if (modelsWhy) {
        lines.push(({
          "not-writable": t("Restore incomplete — Ollama models not restored, or not all of them, because this app cannot write to their folder"),
          "no-space": t("Restore incomplete — Ollama models not restored, or not all of them, because the disk is full"),
        })[modelsWhy] || t("Restore incomplete — Ollama models not restored, or not all of them, because their folder could not be used"));
      }
      if (p.models_beside_another) lines.push(t("The Ollama models were put into the app's own model folder (models/ollama in your data folder). This app cannot write to another folder of Ollama models on this computer: if your Ollama does not list the restored models, it reads that other folder. To use them, let the app run Ollama itself (Settings → AI)."));
      const sameName = p.models_same_name || 0;
      if (sameName) {
        const names = (p.models_same_name_list || []).slice(0, 6).map((r) => `${r.category}/${r.rel}`);
        const hidden = sameName - names.length;
        lines.push(ooLabelText(t("That other folder has a different model of the same name. Both are kept, and the one you get depends on the folder your Ollama reads"),
          fmtNum(sameName, 0) + (names.length ? " — " + names.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "")));
      }
      if (linkedCats.length) {
        lines.push(ooLabelText(t("Restore incomplete — these folders in the backup are links, and a restore never follows a link, so nothing in them was restored. To restore them, copy the real folder into the backup in place of the link"),
          linkedCats.join(" · ")));
      }
      const destLinks = p.refused_dest_links || 0;
      if (destLinks) {
        lines.push(ooLabelText(t("Restore incomplete — not restored, because a link stands on the way to their place in your data folder, and a restore never writes through a link"),
          fmtNum(destLinks, 0)));
      }
      // R778: files that could not be READ. The restore went on without them; each carries one
      // fixed reason, counted here, and a later run restores exactly these. Never "complete" when any.
      const whyText = {
        "denied": t("permission denied"),
        "gone": t("no longer there"),
        "not-a-file": t("not a file"),
        "read-failed": t("could not be read"),
      };
      const unreadAll = (p.unread || []).filter((u) => u && typeof u === "object");
      const named = (list, n, show) => {
        const shown = list.slice(0, 6).map(show);
        const hidden = n - shown.length;
        return shown.length ? " — " + shown.join(" · ") + (hidden > 0 ? " " + tf("+ {n} more (not shown)", { n: hidden }) : "") : "";
      };
      const unreadN = p.unread_total || 0;
      if (unreadN) {
        // Counted by the restore over EVERY unread file, not only the named few.
        const byWhy = {};
        for (const [w0, n0] of Object.entries(p.unread_by_why || {})) {
          if (w0 === "folder-unlisted") continue;
          const w = whyText[w0] ? w0 : "read-failed";
          byWhy[w] = (byWhy[w] || 0) + (Number(n0) || 0);
        }
        const files = unreadAll.filter((u) => u.why !== "folder-unlisted");
        const reasons = Object.keys(byWhy).map((w) => `${whyText[w]} ${fmtNum(byWhy[w], 0)}`).join(" · ");
        lines.push(ooLabelText(tf("Restore incomplete: {n} files not restored, because they could not be read. The rest was restored; run the import again to bring back only these", { n: fmtNum(unreadN, 0) }),
          reasons + named(files, unreadN, (u) => `${u.category}/${u.rel} (${whyText[u.why] || whyText["read-failed"]})`)));
      }
      // Row 730: the approved sentences are whole sentences, so the count follows them as its own one/many
      // frame (never welded into the sentence), then the named few as on the lines above.
      const filesN = (n) => (n === 1 ? tf("{n} file", { n: fmtNum(n, 0) }) : tf("{n} files", { n: fmtNum(n, 0) }));
      // Placed, then found holding other bytes when read again, or not read again at all: left where they
      // are, never counted in "restored" (the restore counts a file only after that second read matches).
      const changedN = p.changed_after_placing || 0;
      if (changedN) {
        lines.push(t("Restore incomplete — some files were changed by another program after they were placed. They were left as found and are not counted as restored.")
          + " " + filesN(changedN) + named(p.changed_after_placing_list || [], changedN, (u) => `${u.category}/${u.rel}`));
      }
      const notReadN = p.placed_not_read_back || 0;
      if (notReadN) {
        lines.push(t("Restore incomplete — some files were placed but could not be read again to check them. They were left in place and are not counted as restored.")
          + " " + filesN(notReadN) + named(p.placed_not_read_back_list || [], notReadN, (u) => `${u.category}/${u.rel}`));
      }
      // A folder that could not be listed is counted APART: how many files it holds is unknown, so it
      // is never added to the file count as if it were one file.
      const unreadDirs = p.unread_folders || 0;
      if (unreadDirs) {
        const dirs = unreadAll.filter((u) => u.why === "folder-unlisted");
        lines.push(ooLabelText(t("Restore incomplete — folders in the backup that could not be listed, so whatever they hold was not restored"),
          fmtNum(unreadDirs, 0) + named(dirs, unreadDirs, (u) => `${u.category}${u.rel ? "/" + u.rel : ""}`)));
      }
      // R777: files in the model-cache folder outside the layout a backup writes there. Never placed.
      const layout = p.refused_layout || 0;
      if (layout) {
        lines.push(ooLabelText(t("Restore incomplete — files in the model folder outside the model cache's own layout, never placed in your data folders"),
          fmtNum(layout, 0)));
      }
      // Row 607 (R899): model-cache files that are not safetensors, GGUF or text. Never placed; each one named.
      const fmtRefused = p.refused_format_total || 0;
      if (fmtRefused) {
        lines.push(ooLabelText(t("Restore incomplete — Hugging Face model files in a format a restore never places (only safetensors, GGUF and text files are restored)"),
          fmtNum(fmtRefused, 0) + named(p.refused_format || [], fmtRefused, (u) => `${u.category}/${u.rel}`)));
      }
      // Row 615: restored weight files are checked for format only, never for what they hold.
      const weightsN = p.hf_weights_restored || 0;
      if (weightsN) {
        lines.push(ooLabelText(t("Model weight files (safetensors, GGUF) restored from the backup; contents not checked beyond format"), fmtNum(weightsN, 0)));
      }
      // Row 613 (R904): members whose place lay inside another category's live folder. Never placed; each named.
      const overlapRefused = p.refused_overlap || 0;
      if (overlapRefused) {
        lines.push(ooLabelText(t("Restore incomplete — files that would have landed inside another kind of data's folder (two of your data folders overlap), never placed there"),
          fmtNum(overlapRefused, 0) + named(p.refused_overlap_list || [], overlapRefused, (u) => `${u.category}/${u.rel}`)));
      }
      // Row 621: members not of their category's own shape, and members whose place lay in a reserved folder.
      const shapeRefused = p.refused_shape || 0;
      if (shapeRefused) {
        lines.push(ooLabelText(t("Restore incomplete — files whose names are not ones the app writes for that kind of data, never placed"),
          fmtNum(shapeRefused, 0) + named(p.refused_shape_list || [], shapeRefused, (u) => `${u.category}/${u.rel}`)));
      }
      const closedRefused = p.refused_closed || 0;
      if (closedRefused) {
        lines.push(ooLabelText(t("Restore incomplete — models not restored, because a model of that name may already be in a folder of Ollama's models on this computer that this app is not allowed to open"),
          fmtNum(closedRefused, 0) + named(p.refused_closed_list || [], closedRefused, (u) => `${u.category}/${u.rel}`)));
        lines.push(t("Let the app read that folder, then import again"));  // not said for models inside an artifact: its second import is skipped as already merged
      }
      const reservedRefused = p.refused_reserved || 0;
      if (reservedRefused) {
        lines.push(ooLabelText(t("Restore incomplete — files that would have landed in a folder other programs run code from (the Hugging Face home outside its model cache, or the vLLM install), never placed there"),
          fmtNum(reservedRefused, 0) + named(p.refused_reserved_list || [], reservedRefused, (u) => `${u.category}/${u.rel}`)));
      }
      const memberLinks = p.refused_symlinks || 0;
      if (memberLinks) {
        lines.push(ooLabelText(t("Not restored — links inside the backup, which a restore never follows"),
          fmtNum(memberLinks, 0)));
      }
      // R780: restored, but not listed in this backup's current manifest -- per category, apart from
      // "not content-verified". The manifest proves no origin, so the line says what they MAY be.
      const label = { wiki_dumps: "Wikipedia dumps", osm_regions: "Offline maps", models: "LLM models", hf_models: "LLM models" };
      const byLabel = {};
      for (const [c, n] of Object.entries(p.restored_unlisted || {})) {
        if (Number(n) > 0) { const k = label[c] || c; byLabel[k] = (byLabel[k] || 0) + Number(n); }
      }
      const unlisted = Object.entries(byLabel);
      if (unlisted.length) {
        lines.push(ooLabelText(t("Restored, but not listed in this backup's current manifest; they may come from an earlier or interrupted backup pass"),
          unlisted.map(([k, n]) => `${t(k)} ${fmtNum(n, 0)}`).join(" · ")));
      }
      const unverified = p.restored_unverified || 0;
      if (unverified) {
        lines.push(ooLabelText(t("Restored, but not content-verified — this backup recorded no checksum for them"),
          fmtNum(unverified, 0)));
      }
      return lines;
    }

    function _v2PlanTable(plan) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = Object.entries(plan || {})
        .map(([tbl, c]) => ({tbl, new: c.new || 0, dup: c.duplicate || 0, conf: c.conflict || 0, conflicts: c.conflicts || []}))
        .sort((a, b) => (b.new + b.conf) - (a.new + a.conf));
      const active = rows.filter(r => r.new || r.dup || r.conf);
      const quiet = rows.length - active.length;
      let html = `<table style="width:100%;font-size:13px;border-collapse:collapse"><thead><tr>` +
        `<th style="text-align:start">${esc(t("Data"))}</th><th>${esc(t("New"))}</th>` +
        `<th>${esc(t("Already present"))}</th><th>${esc(t("Conflicts (your version kept)"))}</th></tr></thead><tbody>`;
      for (const r of active) {
        html += `<tr><td style="padding:2px 6px">${esc(r.tbl)}</td>` +
          `<td style="text-align:center">${r.new ? `<b>${r.new}</b>` : "0"}</td>` +
          `<td style="text-align:center" class="muted">${r.dup}</td>` +
          `<td style="text-align:center">${r.conf ? `<b>${r.conf}</b>` : "0"}</td></tr>`;
        if (r.conflicts.length) {
          const det = r.conflicts.slice(0, 5).map(c => esc(JSON.stringify(c))).join("<br>");
          // A sample is one JSON token with no break opportunity; it may break anywhere
          // rather than widen the table past a phone's dialog (Y1).
          html += `<tr><td colspan="4" class="muted" style="font-size:12px;padding:0 6px 6px;overflow-wrap:anywhere"><details><summary>` +
            esc(t("conflict samples (local value kept)")) + `</summary>${det}</details></td></tr>`;
        }
      }
      html += `</tbody></table>`;
      if (!active.length) html = `<div class="hint">${esc(t("Nothing new: every row in this archive is already in your corpus."))}</div>` ;
      if (quiet > 0) html += `<div class="muted" style="font-size:12px;margin-top:4px">${quiet} ${esc(t("further table(s) with no changes."))}</div>`;
      const autoOff = Number(plan && plan.ai_custom_prompt && plan.ai_custom_prompt.auto_off) || 0;  // row 1512
      if (autoOff > 0) {
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => String(s).replace("{n}", () => v.n));
        html += `<div class="card-caveat" style="margin-top:4px">${esc(tf("AI extractors from this backup that no longer run by themselves on new articles: {n}. To turn one on, edit it under “Custom extractors” in Settings.", {n: fmtNum(autoOff, 0)}))}</div>`;
      }
      return html;
    }
    // Encryption auto-detect (field test 2026-06-22 #10): read the chosen file's
    // first 8 bytes LOCALLY (no upload-to-check) and look for the OOENC1 magic — the
    // exact same signature read_artifact uses — so the passphrase field appears ONLY
    // for an encrypted backup; a plaintext archive needs none. Degrades safely: on any
    // read error it just shows the field (the old always-visible behaviour).


    // restoreBackup() (destructive replace-restore) was REMOVED 2026-06-13:
    // restore is additive-only via the merge restore (Settings → Data & backup).

    // -- Safety (Theme 2): encrypted backup/restore, fetch mode, panic ------ //
    async function loadFetchMode() {
      try {
        const s = await api("/api/safety/settings");
        if ($("fetch-mode")) $("fetch-mode").value = s.fetch_mode || "transparent";
        if ($("http-proxy")) $("http-proxy").value = s.http_proxy || "";
        if ($("discovery-external")) $("discovery-external").checked = !!s.discovery_external_enabled;
        _proxiesInUse = s.proxies_in_use || [];
        _proxyProblem = s.proxy_problem || "";
        _paintProxyInUse();
        onFetchModeChange();
      } catch (e) { /* safety API unavailable -> leave defaults */ }
    }
    //: The proxy addresses protected mode uses, as the server spells them (row 1327): beside the field, which keeps what was typed.
    let _proxiesInUse = [];
    //: Why the stored proxy address cannot be used: one of the server's fixed sentences (src/safety/proxy_address.py), a key of every locale.
    let _proxyProblem = "";
    function _paintProxyInUse() {
      const box = $("proxy-in-use");
      if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const bad = $("proxy-problem");
      if (bad) { bad.hidden = !_proxyProblem; bad.textContent = _proxyProblem ? t(_proxyProblem) : ""; }
      box.hidden = !_proxiesInUse.length;
      box.textContent = _proxiesInUse.length ? t("Proxy in use now: {proxy}").replace("{proxy}", () => _proxiesInUse.join(", ")) : "";
    }
    function onFetchModeChange() {
      const protectedMode = $("fetch-mode") && $("fetch-mode").value === "protected";
      if ($("http-proxy")) $("http-proxy").required = protectedMode;
    }
    // The fields are read from the row the pressed button sits in, never by a bare id lookup:
    // a binding an attacker injected would otherwise read (or be shadowed by) any element of the
    // page with that id, and this one redirects every fetch (audit A-004).
    async function saveFetchMode(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const row = btn && btn.closest ? btn.closest(".row") : null;
      const mode = row && row.querySelector("#fetch-mode");
      const proxy = row && row.querySelector("#http-proxy");
      if (!mode || !proxy) return;
      const body = {fetch_mode: mode.value, http_proxy: proxy.value.trim()};
      // Routing every fetch through a proxy is an egress change: it is confirmed, and the
      // way back to the default (transparent, no proxy) is not.
      if ((body.fetch_mode === "protected" || body.http_proxy) &&
          !confirm(t("Send every fetch through this proxy? You must run and trust the proxy yourself; protected mode cannot guarantee anonymity."))) return;
      try {
        const r = await api("/api/safety/settings", {method: "PUT", body: JSON.stringify(body)});
        _proxiesInUse = (r && r.proxies_in_use) || [];
        _proxyProblem = (r && r.proxy_problem) || "";
        _paintProxyInUse();
        toast("Fetch mode saved.");
        // R765: the switch stopped an AI install that was downloading over a direct connection. Said, never silent.
        if (r && Array.isArray(r.stopped_ai_installs) && r.stopped_ai_installs.length) {
          toast(t("Protected mode is on, so the AI install that was running was stopped: it was downloading over a direct connection, not through your proxy. Switch protected mode off and start it again to finish."), "warn");
        }
      } catch (e) { toast(_failMsg("Save failed: {error}", {message: t(e && e.message ? e.message : String(e))}), "err"); }
    }
    //: The state the discovery result line last reported (null: nothing saved yet), so a
    //: language switch can redraw it. The line is `data-i18n-dyn`: it is written through
    //: t() in the active language, and the walker would otherwise cache that translated
    //: text as "the English" and freeze it (the re-walk's H-2).
    let _discoveryResultOn = null;
    function _paintDiscoveryResult() {
      const box = $("discovery-external-result");
      if (!box || _discoveryResultOn === null) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The disclosure of an egress is a consent string: it ships x12 like the box beside it.
      box.textContent = _discoveryResultOn
        ? t("Enabled: topic-discovery queries will be sent to DuckDuckGo, and each site it returns will be visited.")
        : t("Disabled (the default): no topic query leaves this machine.");
    }
    async function saveDiscoveryExternal(box) {
      // ETH-02/RM-03: the one external-service call is an explicit, knowing opt-in.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The checkbox itself, handed in by its own binding: an element that is not it (an injected
      // one) changes nothing (audit A-004).
      if (!box || box.id !== "discovery-external" || box.type !== "checkbox") return;
      const on = box.checked;
      if (on && !confirm(t("Send your topic-discovery queries to DuckDuckGo and visit each site it returns? Your query leaves this machine, and each of those sites sees your visit."))) {
        box.checked = false;
        return;
      }
      try {
        await api("/api/safety/settings",
          {method: "PUT", body: JSON.stringify({discovery_external_enabled: on})});
        _discoveryResultOn = on;
        _paintDiscoveryResult();
        toast(on ? t("External topic discovery enabled.") : t("External topic discovery disabled."));
      } catch (e) {
        box.checked = !on;  // revert the visual state on failure
        toast(_failMsg("Save failed: {error}", e), "err");
      }
    }
    // -- At-rest encryption (PR-E): doctor attestation + one-way encrypt ----- //
    //: The last /api/system/doctor reading the at-rest lines were drawn from, so a language
    //: switch redraws them from it without a request (the re-walk's U-2). #atrest-state is
    //: `data-i18n-dyn`: its lines are composed at render time in the active language, and
    //: the walker would cache "المجموعة: " as the English and never let it go.
    let _atRestDoc = null;
    async function loadAtRestState() {
      const box = $("atrest-state"); if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!_atRestDoc) box.textContent = t("Checking…");
      try {
        _atRestDoc = await api("/api/system/doctor");
        _renderAtRest();
      } catch (e) { box.textContent = e.message; }
      _renderAtStartRequest();
      _unencryptedPanel();
    }
    // Row 1021 (R1062): a request to encrypt at the next start is said in the panel, with a button that withdraws it.
    let _atStartSeq = 0;
    async function _renderAtStartRequest() {
      const panel = $("atrest-encrypt"); if (!panel) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const mine = ++_atStartSeq;
      let offer = null;
      try { offer = await api("/api/system/encrypt-at-next-start"); } catch (_e) { offer = null; }
      if (mine !== _atStartSeq) return;  // a newer read (after a request or a cancel) draws the line
      let line = panel.querySelector("#atrest-at-start");
      if (!offer || !offer.requested) { if (line) line.remove(); return; }
      if (!line) {
        line = document.createElement("div");
        line.id = "atrest-at-start";
        line.className = "caveat";
        panel.insertBefore(line, panel.firstChild ? panel.firstChild.nextSibling : null);
      }
      line.replaceChildren();
      const words = document.createElement("span");
      ooLive(words, () => t("Encryption is asked for the next start: when the app starts again, it asks for the passphrase before it opens anything, and is unavailable while it encrypts. Until then the library stays NOT encrypted."));
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "secondary";
      ooLive(cancel, () => t("Cancel the encryption at the next start"));
      cancel.addEventListener("click", async (ev) => {
        if (ev.isTrusted !== true) return;
        cancel.disabled = true;
        try {
          await api("/api/system/encrypt-at-next-start", { method: "POST", body: JSON.stringify({ cancel: true }) });
          toast(t("The encryption at the next start is cancelled."), "ok");
        } catch (e) { toast(String(e.message || e), "err"); }
        _renderAtStartRequest();
      });
      line.append(words, " ", cancel);
    }
    // Row 1021 (R1062): after a refusal for room, offer the encryption at the next start where two copies fit and three do not.
    // The passphrase typed here is not sent or kept: it is asked again at that start.
    async function _offerAtNextStart(msg) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      let offer = null;
      try { offer = await api("/api/system/encrypt-at-next-start"); } catch (_e) { return; }
      if (!offer || !offer.offered) return;
      const ask = tf("Encrypting now needs about {now} free for the store \"{store}\" (three copies of it), and {free} is free. At the next start, before anything in the app opens it, about {start} is enough (two copies).", { now: offer.needed_now, store: t(offer.store), free: offer.free, start: offer.needed_at_start })
        + "\n\n" + t("Encrypt at the next start instead? When the app starts again it says the library is not encrypted yet, asks for the passphrase twice, and is unavailable while it encrypts. Your passphrase is not kept until then: you type it again at that start. You can also start without encrypting.");
      if (!confirm(ask)) return;
      try {
        await api("/api/system/encrypt-at-next-start", { method: "POST", body: JSON.stringify({ consent: true }) });
        ooLive(msg, () => t("Encryption is asked for the next start. Restart the app to encrypt."));
        toast(t("Encryption is asked for the next start. Restart the app to encrypt."), "ok");
      } catch (e) { ooLive(msg, () => (ooServerText(String(e.message || "")) !== String(e.message || "") ? ooServerText(String(e.message || "")) : t(String(e.message || "")))); }
      _renderAtStartRequest();
    }
    // A store named as its own line names it (row 153), never by its raw id. A lane is named in the user's words, the same name
    // Settings → Storage and the consent popup use (x12); an unknown kind (a newer build's lane) still shows, by its kind.
    function _atRestLaneWord(k) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return ({ wiki: t("Wikipedia / Wikimedia"), law: t("Law"), osm: t("Maps / OpenStreetMap"),
                medical: t("Medical papers (PubMed)") })[k] || k;
    }
    function _atRestStoreLabel(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tfw = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      return id === "corpus" ? t("Corpus") : id === "custody" ? t("Custody log") : id === "anchors" ? t("Anchor book")
        : String(id).startsWith("lane:") ? tfw("Source store ({kind})", { kind: _atRestLaneWord(String(id).slice(5)) })
        : String(id).startsWith("corpus:seg-") ? tfw("Library part {n}", { n: String(id).slice(11) }) : String(id);
    }
    function _renderAtRest() {
      const box = $("atrest-state"), d = _atRestDoc;
      if (!box || !d) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tfw = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      // Row 149: a store under another passphrase reads as that, and an unreadable one says why; neither reads as "not created yet".
      const why = { permission: "permission refused",
                    short_header: "the file is too short to be a database", io: "a read error" };
      const word = (s) => !s ? t("not created yet")
        // R821: "encrypted" only with evidence (a key opened it, or this installation's record names it); a header alone only looks so
        : s.state === "encrypted" ? (s.evidence === "record" ? t("Encrypted, per this installation's record (not yet checked with your key)") : t("Encrypted (SQLCipher 4)"))
        : s.state === "looks_encrypted" ? t("Looks encrypted; not yet checked with your key")
        : s.state === "plaintext" ? t("NOT encrypted")
        : s.state === "not_this_key" ? t("This passphrase does not open it (it may be encrypted with another passphrase, or damaged)")
        : s.state === "unreadable" ? tfw("Cannot be read: {why}", { why: t(why[s.reason] || why.io) })
        : s.state === "busy" ? t("In use right now, try again in a moment")
        : t("not created yet");
      const names = (ids) => ids.map(_atRestStoreLabel).join(", ");
      const ar = d.at_rest || { complete: false, pending: [], not_this_key: [], plaintext_snapshots: [] };
      const pending = Array.isArray(ar.pending) ? ar.pending : [];
      const foreign = Array.isArray(ar.not_this_key) ? ar.not_this_key : [];
      // A busy store whose header could not be read is in "busy" but not in "unchecked": both are "not checked yet".
      const unchecked = [...new Set([].concat(Array.isArray(ar.unchecked) ? ar.unchecked : [], Array.isArray(ar.busy) ? ar.busy : []))];
      // R742: the whole set first, and never "encrypted" while one of its stores is not; the
      // unencrypted copies still on the disk are listed below it (row 1497), so "encrypted" is never read as "no plaintext anywhere".
      let overall = "";
      if (d.corpus.state === "encrypted" && pending.length) {
        overall = `<div class="caveat"><b>${esc(tfw("Not finished: {n} store(s) still unencrypted beside the encrypted library. They are finished at the next unlock, or type your passphrase below and press the encrypt button to finish now.", { n: fmtNum(pending.length, 0) }))}</b></div>`;
      } else if (ar.complete) {
        overall = `<div><b>${esc(t("Your library, its custody log and its source stores are encrypted."))}</b></div>`;
      }
      // Row 1390: "encrypted" above is about those stores only: ordinary files are never encrypted, and an encrypted library always
      // says so, never behind a click. Row 1497: the older copies are looked for and listed just below (_unencryptedLoad).
      const outside = !["plaintext", "absent", "n/a"].includes(d.corpus.state);
      const besides = !outside ? "" :
        `<div class="caveat">${esc(t("Not encrypted: ordinary files in the app's folders, which anyone who can read this disk can read. They are your annotations; bulletins and drafts; the Home briefing (article titles and links); your word lists and calendars, and some settings files; files saved by Diagnostics; logs, reports and working files, which can name sources and articles; and downloads such as Wikipedia dumps, maps and AI models, with the sign-in token for model downloads if one was saved. Only full-disk encryption protects these files."))}</div>`;
      // R821: a library that only LOOKS encrypted while a key is held is "not checked yet" too, never counted as encrypted
      if (ar.key_held && d.corpus.state === "looks_encrypted" && !unchecked.includes("corpus")) unchecked.unshift("corpus");
      if (ar.key_held && (d.corpus.state === "encrypted" || d.corpus.state === "looks_encrypted") && unchecked.length) {
        // Row 153: while a store is in use, being encrypted or unreadable the summary says so (beside a pending line too).
        overall += `<div class="caveat">${esc(tfw("Not checked yet against this passphrase: {names} (in use, being encrypted, or a read error). Until then, do not count them as encrypted. Open this panel again in a moment.", { names: names(unchecked) }))}</div>`;
      }
      if (foreign.length) {
        overall += `<div class="caveat">${esc(tfw("These stores do not open with this passphrase (another passphrase, or a damaged file) and are left as they are: {names}.", { names: names(foreign) }))}</div>`;
      }
      // Row 1642: a whole library in the clear that nothing else on this page would name
      const old = ar.old_library;
      if (outside && old && old.path) {
        overall += `<div class="caveat"><b>${esc(tfw("An unencrypted library that the app does not use lies in the data folder: {path} ({size}, last changed {date}). Anyone who can read this disk can read it. The app can't know whether you still need it, so it leaves it there: look at it before you delete it.", { path: String(old.path), size: humanBytes(old.bytes || 0), date: _unencryptedDate(old) }))}</b></div>`;
      }
      // Row 1619: said for an encrypted library only; none of them is one of the stores listed below
      const beside = Array.isArray(ar.beside_library) ? ar.beside_library : [];
      if (outside && beside.length) {
        overall += `<div class="caveat">${esc(tfw("Beside your library are unencrypted files that the app does not use and leaves as they are: {names}. The app keeps its own source stores in the data folder. These files may be an older copy of your data or belong to another program: check them before you delete them.", { names: beside.join(", ") }))}</div>`;
      }
      // Row 1048 (R1036): what an interrupted encryption left; the stores' own state is read from their files on the lines below
      const leftovers = Array.isArray(ar.export_leftovers) ? ar.export_leftovers : [];
      if (leftovers.length) {
        overall += `<div class="caveat">${esc(tfw("Copies left by an encryption that did not finish: {names}. Each store's own state is shown below, read from its file. You can delete these copies under Import, Safety copies.", { names: leftovers.join(", ") }))}</div>`;
      }
      const lanes = d.lanes && typeof d.lanes === "object" ? Object.keys(d.lanes).sort() : [];
      // Each line on the locale's label frame (R2), not an English colon.
      box.innerHTML = overall +
        `<div>${ooLabelHtml(esc(t("Corpus")), `<b>${esc(word(d.corpus))}</b>`)}` +
        (d.corpus.cipher ? ` <span class="muted">${esc(d.corpus.cipher)}</span>` : "") + `</div>` +
        `<div>${ooLabelHtml(esc(t("Custody log")), `<b>${esc(word(d.custody_log))}</b>`)}</div>` +
        (d.anchor_book && d.anchor_book.state !== "absent" ? `<div>${ooLabelHtml(esc(t("Anchor book")), `<b>${esc(word(d.anchor_book))}</b>`)}</div>` : "") +
        lanes.map((k) => `<div>${ooLabelHtml(esc(tfw("Source store ({kind})", { kind: _atRestLaneWord(k) })), `<b>${esc(word(d.lanes[k]))}</b>`)}</div>`).join("") + besides;
      // The panel stays for a plaintext library, and (R742) for an encrypted one whose other stores are not finished.
      $("atrest-encrypt").style.display = (d.corpus.state === "plaintext" || (d.corpus.state === "encrypted" && pending.length)
        || (ar.key_held && d.corpus.state === "looks_encrypted")) ? "" : "none";
    }
    const _OTHER_NAME_BEFORE = "One of your databases has another name on this disk (a hard link). That other name will still lead to the unencrypted file after the encryption, and you will have to delete it yourself.";
    const _OTHER_NAME_AFTER = "Another name on this disk (a hard link) still leads to the unencrypted file of one of your databases. Delete that other name yourself.";
    async function encryptCorpus(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The fields come from the encrypt panel the pressed button sits in (never a bare id lookup:
      // the first element of the page with that id would be read), and the button must be inside it
      // (audit A-004). This encrypts the whole corpus under a passphrase with no recovery, so it
      // asks, as panicWipe does.
      const box = btn && btn.closest ? btn.closest("#atrest-encrypt") : null;
      if (!box) return;
      const field = (id) => box.querySelector("#" + id);
      const msg = field("atrest-msg");
      if (!field("atrest-consent").checked) { ooLive(msg, () => t("Tick the consent box first.")); return; }
      // Row 1505 (3): a database with a second name (a hard link): that name keeps the unencrypted file, said before and after
      const linked = ((_atRestDoc && _atRestDoc.at_rest && _atRestDoc.at_rest.other_names) || []).length > 0;
      if (!confirm(t("Encrypt the corpus with this passphrase? It will be required at every start and there is no recovery.")
        + (linked ? "\n\n" + t(_OTHER_NAME_BEFORE) : ""))) return;
      btn.disabled = true; ooLive(msg, () => t("Encrypting — this rewrites the whole database…"));
      try {
        const r = await api("/api/system/encrypt-db", { method: "POST", body: JSON.stringify({
          passphrase: field("atrest-pw1").value, confirm: field("atrest-pw2").value, consent: true })});
        const named = Object.values((r && r.reports) || {}).some((x) => x && x.other_names > 0);
        const keysLeft = (((r && r.reports) || {})["signing keys"] || {}).left || [];  // row 1497
        ooLive(msg, () => [named ? t(_OTHER_NAME_AFTER) : "", keysLeft.length ? t("A signing key could not be encrypted and is still stored in plain form. It still works, and the app tries again at the next unlock.") : ""].filter(Boolean).join(" "));
        // "Encrypted" only when every store is (R742); the panel below says which are not.
        // Row 1642: an old library the app does not use is named by the panel and keeps no finished encryption unconfirmed.
        if (r && (r.encrypted || (r.at_rest || {}).stores_encrypted)) toast(t("Encrypted. Your passphrase is now required at every start — there is no recovery."), "ok");
        loadAtRestState();
      } catch (e) {
        // A keyed refusal (the library still in use R741, a partial run R742) is translated whole; a store refused for room (R793)
        // is read back into its parts by ooServerText, alone or after the partial words.
        const said = String(e.message || "");
        const partial = "The library is now encrypted with this passphrase and stays open with it: keep the passphrase, it is required at every start. Some other stores could not be encrypted yet and are still unencrypted; they are finished at the next unlock, or press the encrypt button again now. Settings shows which.";
        // Drawn through ooLive (row 366(c)): the refusal follows a language switch.
        ooLive(msg, () => said.startsWith(partial) && said.length > partial.length
          ? t(partial) + " " + ooServerText(said.slice(partial.length).trim()) + (linked ? " " + t(_OTHER_NAME_AFTER) : "")
          : (ooServerText(said) !== said ? ooServerText(said) : t(said)) + (linked && said === partial ? " " + t(_OTHER_NAME_AFTER) : ""));
        loadAtRestState();  // a partial run changed the state: the library is encrypted and open with its key
        // Row 1021: a refusal for room before anything was encrypted may be met at the next start with two copies instead of three
        if (said.startsWith("Not enough free space to encrypt the store")) _offerAtNextStart(msg);
      }
      finally { btn.disabled = false; }
    }

    // encryptedRestore() (destructive replace-restore) was REMOVED 2026-06-13:
    // restore is additive-only via the merge restore (the signed backup artifact).
    // Row 1027 (R1021): what the panic wipe (and an uninstall that wipes the data) removes from this browser's storage:
    // every entry this page keeps that names the reader's own content (a place, searches and their tabs, a Lead's
    // provenance, a folder path, the simple view's open search). Preferences (theme, language) stay.
    function _wipePageStorage() {
      const keys = ["oo.climate.place", "oo.an.tabs.v1", "oo.search.history.firstrun", "oo.export.lastDir",
        "oo.feed.mark.shuffled", "oo.feed.mark.recent"];
      try {
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const k = localStorage.key(i);
          if (k && k.startsWith("oo.an.prov.")) keys.push(k);
        }
      } catch (_e) { /* storage may be unavailable */ }
      for (const k of keys) {
        try { localStorage.removeItem(k); } catch (_e) { /* storage may be unavailable */ }
      }
      try { if (typeof sessionStorage !== "undefined") sessionStorage.removeItem("oo.ui.simple.state"); } catch (_e) { /* idem */ }
    }
    async function panicWipe() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Security dialog must be readable in the operator's language (field test
      // 2026-06-19 #64). The typed keyword stays the literal ASCII "WIPE" so the
      // confirmation never depends on locale-specific input.
      // Row 610: where the erase cannot rewrite an unencrypted main database's body (the first-page fallback, Windows, R817 (4)),
      // that is said BEFORE the confirmation, not only in the result. Read from the at-rest state the page holds, or asked for once.
      // Said when in doubt (security read A): a state that cannot be read within 2 s, a missing field, or "absent" (a header the
      // server could not open reads as absent on Windows) all keep the line; only a known rewrite, or a store known to be
      // encrypted or not SQLite, drops it.
      // A second click while that read waits opens no second confirmation (security read B).
      if (panicWipe._asking) return;
      let atRest = _atRestDoc;
      if (!atRest) {
        panicWipe._asking = true;
        try {
          atRest = await Promise.race([api("/api/system/doctor"), new Promise((resolve) => setTimeout(() => resolve(null), 2000))]);
        } catch (_e) { atRest = null; } finally { panicWipe._asking = false; }
      }
      const corpusState = atRest && atRest.corpus ? atRest.corpus.state : null;
      const firstPageOnly = !atRest || (atRest.erase_rewrites_plaintext_body !== true
        && !["encrypted", "n/a"].includes(corpusState));
      // Row 1025 (R1020) + row 1027 (R1021): the wipe reaches what this page stored in the browser, never the browser's own
      // cache and history, and says so in the same breath.
      if (!confirm(t("PANIC WIPE: irreversibly delete the corpus, the keys and the app’s logs on this machine, and the searches this page kept in the browser?") + "\n\n" +
                   t("Your browser's own history and cache are outside the app's reach: its history keeps the addresses of the pages you opened here, searches included, and versions up to 0.6.0 also let its cache keep the articles you read. Clear them in your browser (Clear browsing data: browsing history and cached files).") + "\n\n" +
                   (firstPageOnly ? t("On this system, the erase overwrites only the first page of an unencrypted main database; the rest of that file is deleted but not overwritten, so it may be recoverable from the disk.") + "\n\n" : "") +
                   t("This cannot be undone. Type-confirm follows."))) return;
      if (prompt(t("To confirm, type WIPE in capitals:")) !== "WIPE") {
        toast(t("Panic wipe cancelled."), "err"); return; }
      const wipedBefore = window._ooWiped === true;
      let paintBefore = null;
      try {
        // R818 (a): an unencrypted main database is overwritten in full after it is deleted, which may take minutes: said before,
        // as information only (nothing to answer). Read from the at-rest state the page holds, or asked for once here.
        // Only where the erase rewrites the body after the delete (not the first-page fallback, Windows).
        if (atRest && atRest.erase_rewrites_plaintext_body === true && atRest.corpus && atRest.corpus.state === "plaintext") {
          toast(t("Overwriting the unencrypted main database may take several minutes. Closing this page does not stop it; quitting the app does, and by then the file is already deleted."), "ok");
        }
        // Row 1027 (R1021): what this page kept in the browser goes first (the Climate place, R683, the search tabs and the
        // rest of _wipePageStorage's list), so a failed or refused server wipe still removes it.
        _wipePageStorage();
        // Row 1610: the answer comes only once every unencrypted database is overwritten in full, so the page says that it is running.
        // An earlier wipe's result and its buttons come back if this one fails.
        paintBefore = _panicPaint;
        _panicPaint = null;
        ooLiveHtml($("panic-result"), () => `<span class="hint">${esc(t("The erase is running. It can take several minutes when a database is not encrypted. Closing this page does not stop it; quitting the app does."))}</span>`);
        // Phase 1 — instant crypto-erase (destroys the SQLCipher salt; fast at any size).
        // Row 1627: from here the app counts as locked, and a background request must not take this page to the lock screen: the
        // wipe's result and its overwrite are here (app-core.js api()).
        window._ooWiped = true;
        const r = await api("/api/safety/panic", {method: "POST", headers: await _wipeHeaders(), body: JSON.stringify({confirm: true})});
        _wipePageStorage();   // once more: another open window of the app may have written in between
        // R815 (3): the crypto-erase guarantee only for a main database KNOWN to be encrypted; plaintext or unknown fails closed.
        const plaintext = r.encrypted_corpus !== true;
        // R792, read here before the offer below: it says what an encrypted library's overwrite is for only when there was one.
        const holder = r.other_holder || "unknown";
        // R798: a folder the erase could not list holds files it never checked, so that result is never clean either.
        const unlisted = Number(r.unlisted_folders) || 0;
        // Row 1326: what is mounted inside the data folder from another place is left alone and named, so that result is never clean.
        const mountsLeft = Array.isArray(r.mounts_left) ? r.mounts_left.map(String) : [];
        const migrationLeft = Array.isArray(r.migration_copy_left) ? r.migration_copy_left.map(String) : [];  // row 1623: the copy migrate-countries made, still there
        // R797 (row 332): a file whose rewrite stopped short (to keep free disk space, or on an error) was only partially overwritten.
        const partial = Number(r.partially_overwritten) || 0;
        // Row 332, Revision 3: a file it could not overwrite at all (a read-only key file), counted once, apart from the two above.
        const failed = Number(r.not_overwritten) || 0;
        // R802: a data folder the erase removed whole that is there again when it ends was written into after it, so that result is never clean.
        const back = r.folder_back === true;
        // A data folder the erase could not remove at all (a link, an entry it could not delete) is said as that, never as "came back".
        // R806: a folder kept ON PURPOSE (it holds items the app did not create) is said as kept, never as "could not be removed".
        const keptForeign = r.folder_kept_foreign === true;
        const keptCount = Number(r.kept_items) || 0;  // 0 when keys could not be listed: then the "could not list" notice speaks
        // Row 378 (R836 Q2): the shaped folders that still hold items the erase left (the app's own folder names, with a count each).
        const shapedLeft = (r.shaped_left && typeof r.shaped_left === "object") ? r.shaped_left : {};
        const shapedFolders = Object.keys(shapedLeft).filter((f) => Number(shapedLeft[f]) > 0).sort();
        const shapedN = shapedFolders.reduce((a, f) => a + (Number(shapedLeft[f]) || 0), 0);
        const hfTokenLeft = Array.isArray(r.hf_token_left) ? r.hf_token_left.map(String) : [];
        // R839 / R840 (row 438): files with another name elsewhere on the disk, counts only
        const lf = (r.linked_files && typeof r.linked_files === "object") ? r.linked_files : {};
        const linkedWritten = Number(lf.written) || 0, linkedLeft = Number(lf.left) || 0, linkedRefused = Number(lf.refused) || 0, linkedKeys = Number(lf.keys) || 0;
        // ...but anything ELSE left at its top is a removal that failed, and "kept" never hides it (R806 / R807).
        const notRemoved = !back && r.scope === "data-folder" && r.removed === false && r.drive_absent !== true && r.drive_lost !== true && (!keptForeign || (r.not_removed || []).length > 0);
        // R806 (5) never follows a keys folder that is a link; the app's own keys may be where it points, so the result is never clean.
        const keysLink = r.keys_link === true;
        // Anything of the app's whose removal failed (a key file in a kept keys folder, an entry in a folder it does not own) is never clean.
        // Row 458: a list field that is not an array (a string, an object) reads as empty, never as .join on it.
        const _list = (v) => (Array.isArray(v) ? v.map(String) : []);
        const keysLeftNames = _list(r.keys_left_names), leftUntouched = _list(r.left_untouched), leftCommon = _list(r.left_common_names);
        const keysLeft = Number(r.keys_left) || 0;  // the app's own key files still in keys (their unlink failed): a count only
        const leftOver = (r.not_removed || []).length > 0 || keysLeft > 0;
        // Row 1238 (R1112): the app's log folder (audit): what was removed, and by name what is still there (never said to be gone).
        const audit = r.audit_logs && typeof r.audit_logs === "object" ? r.audit_logs : null;
        const auditLeft = audit && Array.isArray(audit.left) ? audit.left.map(String) : [];
        // removed without being written (a link, a file that also had another name): its content may still be on the disk
        const auditUnwritten = audit && Array.isArray(audit.removed_not_overwritten) ? audit.removed_not_overwritten.map(String) : [];
        // not the app's (an operator's file, a folder): named, never erased, never counted against the erase
        const auditKept = audit && Array.isArray(audit.kept) ? audit.kept.map(String) : [];
        // at most 20 names per list on the page, then how many more (as the command line says them)
        const auditNames = (xs) => esc(xs.slice(0, 20).join(", ")) + (xs.length > 20 ? " " + esc(window.OOI18N && OOI18N.tf ? OOI18N.tf("+ {n} more (not shown)", { n: xs.length - 20 }) : `+ ${xs.length - 20} more (not shown)`) : "");
        const auditSaid = !!audit && !!(audit.not_erased || Number(audit.seen) || auditUnwritten.length || auditLeft.length || auditKept.length);
        // R809: the marked data drive was not there (nothing on it touched: a FAILURE, never "removed", never clean), or it went away
        // during the erase (partially erased, the rest not checked).
        const driveAbsent = r.drive_absent === true;
        const driveLost = r.drive_lost === true;
        // R820 (6): an encrypted main database whose first page could not be overwritten keeps its key on the disk: never clean.
        const keyLeft = r.corpus_encryption === "encrypted_key_left";
        // R828 (2): the app's at-rest record could not be overwritten and removed: "key material may remain", never clean.
        const recordLeft = r.at_rest_record === "left";
        // R823: database copies that could not be shown to be encrypted, rewritten in full (said apart), or left short of that.
        const _sumOf = (o) => (o && typeof o === "object") ? Object.values(o).reduce((a, v) => a + (Number(v) || 0), 0) : 0;
        const copiesOver = _sumOf(r.copies_overwritten);
        const copiesShort = _sumOf(r.copies_partially_overwritten) + _sumOf(r.copies_not_overwritten);
        // R826: the split corpus's segments, by count: rewritten in full without evidence (said apart), or left short of that.
        const seg = r.corpus_segments && typeof r.corpus_segments === "object" ? r.corpus_segments : {};
        const segOver = Number(seg.overwritten) || 0;
        // Security reads (row 402): a corpus folder that could not be reached counts too (the server says "not_overwritten" with no file)
        const segShort = Math.max((Number(seg.partially_overwritten) || 0) + (Number(seg.not_overwritten) || 0) + (Number(seg.left) || 0),
          (seg.corpus === "not_overwritten" || seg.corpus === "partially_overwritten") ? 1 : 0);
        // Row 1610: each database kept apart from the library (the custody log, a lane) that was not encrypted, or not shown to be: one line per store.
        const separate = Array.isArray(r.separate_stores) ? r.separate_stores.filter((s) => s && typeof s === "object") : [];
        const clean = holder === "none" && unlisted === 0 && partial === 0 && failed === 0 && !back && !notRemoved && !keysLink && !leftOver && !shapedN && !hfTokenLeft.length && !mountsLeft.length && !migrationLeft.length && !linkedLeft && !linkedRefused && !linkedKeys && !driveAbsent && !driveLost && !plaintext && !keyLeft && !recordLeft && !copiesShort && !segShort && !auditLeft.length && !auditUnwritten.length && !separate.length;
        // R815 (2)/(4): the plaintext main database kept outside the data folder, said apart from the file count, never in it.
        const tfwNow = (window.OOI18N && OOI18N.tf)
          ? OOI18N.tf
          : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
        const ps = r.plaintext_store && typeof r.plaintext_store === "object" ? r.plaintext_store : null;
        // R819 (4) / R820 (6): a main database whose encryption could not be determined is never called "unencrypted" in words.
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
        // R819 (4): the three states, said beside the result: encrypted (key data overwritten), not encrypted, could not be determined.
        const encLine = {
          encrypted: "The main database was encrypted, and its key data was overwritten.",
          encrypted_key_left: "The main database was encrypted, but its first page could not be overwritten, so its key may still be on the disk.",
          not_encrypted: "The main database was not encrypted.",
          unknown: "Whether the main database was encrypted could not be determined.",
        }[r.corpus_encryption] || "";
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
        // R818 (c): once overwritten in full, its other names lead to the overwritten content; in part, to partly overwritten content.
        // Row 366(c): the words below are functions, so the result's render (ooLiveHtml) translates them again on a switch.
        const storeWords = (first, st) => [first]
          .concat(st.state === "first_page" ? [t("The rest was not overwritten.")] : [])  // row 610: always, Windows' fallback too
          .concat(storeReason[st.reason] ? [t(storeReason[st.reason])] : [])
          .concat(st.touched === true ? [t(st.deleted === true ? "It was deleted." : "It could not be deleted: remove it by hand.")] : [])
          .concat(Number(st.other_names) > 0 ? [tfwNow(st.state === "overwritten"
            ? "Other names for it remain on the disk and now lead to the overwritten content, so a copy kept under another name is no longer usable (count: {n})."
            : st.state === "partially_overwritten"
              ? "Other names for it remain on the disk and now lead to partly overwritten content; parts of the old content may still be readable through them (count: {n})."
              : "Other names for it remain on the disk and lead to the same file (count: {n}).", { n: fmtNum(Number(st.other_names), 0) })] : [])
          .join(" ");
        const psWords = () => !psState ? "" : storeWords(t(psState), ps);
        // Row 1610: the same words for each separate store, its file name first (kept left-to-right).
        const separateHtml = () => separate.map((st) => {
          const first = tfwNow(st.form === "plain" ? "{store}: this database was not encrypted." : "{store}: this database could not be confirmed as encrypted.",
            { store: "\u0001store\u0002" });
          const state = {
            overwritten: "It was overwritten in full.",
            partially_overwritten: "It was only partially overwritten.",
            first_page: "Its first page was overwritten.",
          }[st.state] || "It was not overwritten.";
          return `<div class="card-caveat">${esc(storeWords(first + " " + t(state), st)).replace("\u0001store\u0002", () => `<bdi translate="no" dir="ltr">${esc(String(st.store))}</bdi>`)}</div>`;
        }).join("") + (separate.length ? `<div class="card-caveat">${esc(t("Old pages of these databases may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."))}</div>` : "");
        // R815 (3): said plainly, visible beside the result, whenever there was a main database that is not known to be encrypted.
        const plainNote = plaintext && (driveAbsent ? !!ps : (r.encrypted_corpus === false || Number(r.files_seen) > 0 || !!ps));
        // Phase 2 — the full free-space overwrite, offered honestly per store state. When the erase may be incomplete, the
        // notice beside the result already asks for it. Rows 1579 and 1627: after the erase of an encrypted library, clean or not, it is the
        // step against someone who has the disk and the passphrase, with three passes recommended.
        const rec = () => plaintext
          ? (r.encrypted_corpus === false ? t("Your store was not encrypted, so a full disk-overwrite is recommended before you stop.")
            : t("Your store could not be confirmed as encrypted, so a full disk-overwrite is recommended before you stop."))
          : t("Someone who has this disk and your passphrase may still be able to read the erased library from freed disk space. The step against this is to overwrite the free disk space now. Three passes are recommended: in tests, one pass was not enough.") +
            " " + t("Plaintext left on the disk from before the corpus was encrypted in place is not covered by this: overwriting free space may reach it, but not reliably on SSDs or copy-on-write file systems, and only full-disk encryption that was on when it was written protects it.");
        // The file count is ONE keyed frame, its numbers grouped (R14).
        const tfw = (window.OOI18N && OOI18N.tf)
          ? OOI18N.tf
          : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
        // R792: only "none" is a clean erase. Another program that still had the database open may have written the key material
        // back into the files it holds ("held"), and on Windows, or when the check failed, the erase cannot tell ("unknown"): the
        // result is then never clean, and the notice stays visible beside it.
        // R809: with the drive absent or lost no free-space overwrite is offered below, so the note never points at one.
        const noOverwrite = driveAbsent || driveLost;
        const holderNote = () => holder === "held"
          ? (noOverwrite
            ? t("Another program had the database open during the erase, so the erase may be incomplete: that program may have written the database’s key material back to the disk. Close that program or restart the computer.")
            : t("Another program had the database open during the erase, so the erase may be incomplete: that program may have written the database’s key material back to the disk. Close that program or restart the computer, then run a full overwrite of free disk space below."))
          : (noOverwrite
            ? t("The erase could not check whether another program had the database open. If one did, the erase may be incomplete: close such a program or restart the computer.")
            : t("The erase could not check whether another program had the database open. If one did, the erase may be incomplete: close such a program or restart the computer, then run a full overwrite of free disk space below."));
        _panicScrubs = [];  // a new wipe's result replaces the overwrites listed under the last one, as it always did
        _panicPaint = () =>
          `<span class="pill warn">${esc(t(driveAbsent ? "erase failed" : clean ? "crypto-erased" : "erase may be incomplete"))}</span> ` +
          // R809: with the drive absent the count is only what was erased ELSEWHERE, said as that, never as the erase's success.
          `${esc(tfw(driveAbsent ? "Files erased outside the data drive: {done} of {total}." : "{done} of {total} files erased.", { done: fmtNum(r.files_wiped || 0, 0), total: fmtNum(r.files_seen || 0, 0) }))} ` +
          // R812 (a): a folder at the drive's path that could not be identified (or that changed before the erase wrote on it).
          (driveAbsent ? `<div class="card-caveat">${esc(r.drive_unidentified === true
            ? t("The data drive could not be identified. Nothing on it was checked or erased. The data on that drive still exists.")
            : t("The data drive was not present. Nothing on it was checked or erased. The data on that drive still exists."))}</div>` : "") +
          // R812 (decision 1): the connections on that drive are kept open, never closed, so its key stays in memory: said.
          // R813: the cost, and what to do; when the app closes itself (row 389), the cost alone, then the sentence that it is closing.
          (r.drive_key_in_memory === true ? `<div class="card-caveat">${esc(r.app_closing === true
            ? t("The key to the data on that drive stays in this app’s memory until the app is closed.")
            : t("The key to the data on that drive stays in this app’s memory until the app is closed: close the app now."))}</div>` : "") +
          // R813 row 389: the server closes itself a few seconds after this answer, so the key leaves its memory.
          (r.app_closing === true ? `<div class="card-caveat">${esc(t("The app is closing itself now, so that the key leaves its memory. Open the app again to go on."))}</div>` : "") +
          (driveLost ? `<div class="card-caveat">${esc(t("The data drive disconnected during the erase: it was only partially erased, and what was left on it could not be checked."))}` +
            // R812 (b): only when the erase had already made the app forget the drive's id (it is never restored).
            (r.drive_forgotten === true ? ` ${esc(t("Data on that drive may partly still exist. The app no longer remembers this drive, so it will not recognise or erase it on a later launch unless it is set up again."))}` : "") +
            `</div>` : "") +
          (encLine ? `<div class="${r.corpus_encryption === "encrypted" ? "hint" : "card-caveat"}">${esc(t(encLine))}</div>` : "") +
          (psState ? `<div class="card-caveat">${esc(psWords())}</div>` : "") +
          (plainNote ? `<div class="card-caveat">${esc(r.encrypted_corpus === false
            ? t("The main database was not encrypted, so no key was destroyed: old pages of it may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy.")
            : t("The main database could not be confirmed as encrypted, so this erase cannot promise it is unreadable: old pages of it may remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."))}</div>` : "") +
          separateHtml() +
          (clean ? `${esc(t("The key data of the encrypted library was overwritten: without the passphrase, the library cannot be read."))} ` : "") +
          `<span class="muted">${esc(t(r.limit || ""))}</span>` +
          // Row 1337: the app went offline when the wipe was asked for, and stays so whatever the erase answered.
          (r.offline === true && !clean ? `<div class="hint">${esc(t("Offline — every new network request is refused. One in-flight request may finish."))}</div>` : "") +
          (holder === "none" ? "" : `<div class="card-caveat">${esc(holderNote())}</div>`) +
          // R806 (4): one of two outcomes for the folder, a count and never the names of what was kept.
          (keptForeign
            ? (keptCount ? `<div class="card-caveat">${esc(tfw("The data folder was kept because it holds items the app did not create (count: {n}).", { n: fmtNum(keptCount, 0) }))}</div>` : "")
            : (r.removed === true ? `<div class="hint">${esc(t("The data folder was removed."))}</div>` : "")) +
          // R836 Q2 (row 378): items left in the app's shaped folders may be the operator's or the app's own under an older name,
          // so the erase of the data folder is said to be not complete; the folders by the app's own names, a count only.
          (shapedN ? `<div class="card-caveat">${esc(tfw("Items were left in the app’s {folders} folders, because the app did not create them or wrote them under an older name: the erase of the data folder is not complete (count: {n}).", { folders: "\u0001folders\u0002", n: fmtNum(shapedN, 0) })).replace("\u0001folders\u0002", () => `<bdi translate="no" dir="ltr">${esc(shapedFolders.join(", "))}</bdi>`)}</div>` : "") +
          // Row 378 (coordinator's ruling amending R837): a Hugging Face sign-in token the erase saw and left, or could not overwrite
          // and remove: a credential only the operator can revoke, said in plain words (the app's own folder names only).
          (hfTokenLeft.length ? `<div class="card-caveat">${esc(tfw("A Hugging Face sign-in token may remain in {folders}: you can revoke it in your Hugging Face account.", { folders: "\u0001folders\u0002" })).replace("\u0001folders\u0002", () => `<bdi translate="no" dir="ltr">${esc(hfTokenLeft.join(", "))}</bdi>`)}</div>` : "") +
          // R839 / R840 (row 438): a file with another name elsewhere: the app's own written all the same; any other not written
          // (contents may remain under that name); a possible copy of the corpus not shown to be the app's left whole. Counts only.
          (linkedRefused ? `<div class="card-caveat">${esc(tfw("Some copies that may hold articles and the salt of their key were left, because they also had another name elsewhere on the disk and could not be shown to be the app’s own: the erase is not complete (count: {n}).", { n: fmtNum(linkedRefused, 0) }))}</div>` : "") +
          (linkedKeys ? `<div class="card-caveat">${esc(tfw("Some key files also had another name elsewhere on the disk and could not be shown to be this installation’s own, so they were not overwritten, only removed from here: their contents may still be readable through that other name, and the erase is not complete (count: {n}).", { n: fmtNum(linkedKeys, 0) }))}</div>` : "") +
          (linkedLeft ? `<div class="card-caveat">${esc(tfw("Some files also had another name elsewhere on the disk, so they were not overwritten, only removed from here: their contents may remain under that other name, and the erase is not complete (count: {n}).", { n: fmtNum(linkedLeft, 0) }))}</div>` : "") +
          (linkedWritten ? `<div class="hint">${esc(tfw("Some of the app’s own files also had another name elsewhere on the disk; they were overwritten all the same, so that other name now leads to overwritten data (count: {n}).", { n: fmtNum(linkedWritten, 0) }))}</div>` : "") +
          (segShort ? `<div class="card-caveat">${esc(tfw("Some corpus files could not be overwritten, or only partially, so the erase may be incomplete (count: {n}).", { n: fmtNum(segShort, 0) }))}</div>` : "") +
          (segOver ? `<div class="hint">${esc(tfw("Corpus files that could not be shown to be encrypted were overwritten in full instead of being crypto-erased (count: {n}).", { n: fmtNum(segOver, 0) }))}</div>` : "") +
          (copiesShort ? `<div class="card-caveat">${esc(tfw("Database copies that could not be shown to be encrypted were only partially overwritten, or not at all, so the erase may be incomplete (count: {n}).", { n: fmtNum(copiesShort, 0) }))}</div>` : "") +
          (copiesOver ? `<div class="hint">${esc(tfw("Database copies that could not be shown to be encrypted were overwritten in full rather than crypto-erased (count: {n}).", { n: fmtNum(copiesOver, 0) }))}</div>` : "") +
          // Row 1238 (R1112): the log folder, its own line: files removed of files seen, and what is still there by name.
          (audit && audit.not_erased ? `<div class="card-caveat">${esc(tfw("The app’s log folder ({folder}) was not erased: remove the log files in it by hand.", { folder: "\u0001folder\u0002" })).replace("\u0001folder\u0002", () => `<bdi translate="no" dir="ltr">${esc(String(audit.path || audit.folder || "audit"))}</bdi>`)}</div>` : "") +
          // the lists are said whether or not the folder itself was erased (what else the report names, such as the install
          // folder's earlier audit/, comes by full path); "." is the folder not erased, said in the line above
          (auditSaid && (!audit.not_erased || auditUnwritten.length || auditKept.length || auditLeft.some((x) => x !== ".")) ? `<div class="${auditLeft.length || auditUnwritten.length ? "card-caveat" : "hint"}">${audit.not_erased ? "" : esc(tfw("The app’s log folder ({folder}): {done} of {total} files overwritten and removed.", { folder: "\u0001folder\u0002", done: fmtNum(Number(audit.overwritten) || 0, 0), total: fmtNum(Number(audit.seen) || 0, 0) })).replace("\u0001folder\u0002", () => `<bdi translate="no" dir="ltr">${esc(String(audit.path || audit.folder || "audit"))}</bdi>`)}` +
            (auditUnwritten.length ? ` ${esc(t("Removed but not overwritten in full (a link, a file that also had another name, or a write that failed), so their content may still be on the disk:"))} <bdi translate="no" dir="ltr">${auditNames(auditUnwritten)}</bdi>` : "") +
            (auditLeft.some((x) => x !== ".") ? ` ${esc(t("These are still in it, so the erase of the logs is not complete: remove them by hand."))} <bdi translate="no" dir="ltr">${auditNames(auditLeft.filter((x) => x !== "."))}</bdi>` : "") +
            (auditKept.length ? ` ${esc(t("Not the app’s, left untouched:"))} <bdi translate="no" dir="ltr">${auditNames(auditKept)}</bdi>` : "") + `</div>` : "") +
          (recordLeft ? `<div class="card-caveat">${esc(t("The app’s at-rest record could not be overwritten and removed, so key material may remain on the disk: the erase may be incomplete."))}</div>` : "") +
          (keysLeft ? `<div class="card-caveat">${esc(tfw("Some of the app’s own key files could not be removed from the {folder} folder, so the erase may be incomplete: remove them by hand.", { folder: "\u0001folder\u0002" })).replace("\u0001folder\u0002", `<bdi translate="no">keys</bdi>`)}` +
            // the app's own exact file names only (never another entry of the folder), so the operator knows which to remove
            (keysLeftNames.length ? ` <bdi translate="no" dir="ltr">${esc(keysLeftNames.join(", "))}</bdi>` : "") + `</div>` : "") +
          (keysLink ? `<div class="card-caveat">${esc(tfw("The {folder} folder in the data folder is a link, which the erase never follows: the app’s signing keys may be where it points, and they were not destroyed. Remove them there by hand.", { folder: "\u0001folder\u0002" })).replace("\u0001folder\u0002", `<bdi translate="no">keys</bdi>`)}</div>` : "") +
          (notRemoved ? `<div class="card-caveat">${esc(t("The data folder itself could not be removed, so something may be left in it: check it and remove it by hand."))}</div>` : "") +
          (back ? `<div class="card-caveat">${esc(t("The data folder existed again when the erase ended, although the erase had removed it: something recreated it afterwards, so the erase may be incomplete. Restart the app, run the wipe again, then run the full free-space overwrite below."))}</div>` : "") +
          (failed ? `<div class="card-caveat">${esc(tfw("Some files could not be overwritten before they were deleted (files: {n}; the app log names them), so the erase may be incomplete. Make them writable, then run the wipe again and a full overwrite of free disk space below.", { n: fmtNum(failed, 0) }))}</div>` : "") +
          (partial ? `<div class="card-caveat">${esc(tfw("Some files were only partially overwritten before they were deleted (files: {n}; {done} of {known}): the rewrite stopped to keep free disk space, or on an error, so the erase may be incomplete. Free some disk space, then run a full overwrite of free disk space below.", { n: fmtNum(partial, 0), done: humanBytes(Number(r.partial_bytes_done) || 0), known: humanBytes(Number(r.partial_bytes_known) || 0) }))}</div>` : "") +
          (unlisted ? `<div class="card-caveat">${esc(tfw("The erase could not list {n} of the folders it was to erase, so it could not check the files in them: the erase may be incomplete. Make those folders readable (the app log names them), then run the wipe again and a full overwrite of free disk space below.", { n: fmtNum(unlisted, 0) }))}</div>` : "") +
          (migrationLeft.length ? `<div class="card-caveat">${esc(t("The command migrate-countries made a whole copy of your library, and this erase did not remove it. Delete it yourself. It is in:"))} <bdi translate="no" dir="ltr">${auditNames(migrationLeft)}</bdi></div>` : "") +
          (mountsLeft.length ? `<div class="card-caveat">${esc(t("These are mounted inside the data folder from another place, so the erase did not remove them. It erased in them only files it knows by the app’s own names: check them by hand."))} <bdi translate="no" dir="ltr">${auditNames(mountsLeft)}</bdi></div>` : "") +
          // R711: in a folder the app does not own, only its files went; the folder and the rest stayed, and the names are in the report.
          (r.scope === "app-only"
            ? `<div class="card-caveat" title="${esc(leftUntouched.join(", "))}">${esc(tfw("Your data folder is not the app’s own: only the app’s files were removed, and {n} other entries were left untouched.", { n: fmtNum(leftUntouched.length, 0) }))}</div>` +
              (leftCommon.length
                ? `<div class="card-caveat">${esc(tfw("Also left, because the name is common and may be yours: {names}. Check them and remove what is the app’s.", { names: leftCommon.join(", ") }))}</div>`
                : "")
            : "") +
          // R809 / R812: no free-space overwrite is offered for a drive that is not there, or that went away during the erase: it
          // would write to whatever disk is at its place.
          (driveAbsent || driveLost ? "" : `<div class="hint" style="margin-top:8px">` +
          (_panicScrubs.some((s) => !s.scrub_not_done) ? "" : `<b>${esc(t("The free disk space has not been overwritten."))}</b> `) + `${esc(rec())}` +
          (_panicOverwriting ? `<div class="card-caveat" style="margin-top:6px">${esc(t("Running full overwrite… this can take a while."))}</div>` :
          `<div class="row" style="gap:6px;margin-top:6px">` +
          `<button class="danger" data-on-click="secureErase(1)">${esc(t("Single pass"))}</button>` +
          `<button class="danger" data-on-click="secureErase(3)">${esc(t("Triple pass (recommended)"))}</button>` +
          `<button class="danger" data-on-click="secureErase(8)">${esc(t("Octuple pass"))}</button></div>`) +
          `<div class="muted" style="margin-top:4px">${esc(t("This may take several hours on a large disk. Restart the app when you are done."))}</div></div>`) +
          `<div class="hint">${esc(t("The app's pages were cleared after the wipe. When you are done, close every tab and window of the app: they may still hold in memory what they showed."))}</div>` +
          // the free-space overwrites run from the buttons above, each listed under it (secureErase)
          _panicScrubs.map(_panicScrubHtml).join("");
        ooLiveHtml($("panic-result"), _panicPaint);
        _clearWipedPages();
        toast(clean ? t("Local data crypto-erased. Restart the app.")
          : driveAbsent ? t("The erase failed. Read the notice under the wipe button.")  // R809: a failure, never "may be incomplete"
          : t("The erase may be incomplete. Read the notice under the wipe button."), clean ? "warn" : "err");
      } catch (e) {
        window._ooWiped = wipedBefore;
        _panicPaint = paintBefore;
        ooLiveHtml($("panic-result"), paintBefore || (() => ""));  // it is not running any more: the failure is said below
        toast(_failMsg("Panic wipe failed: {error}", e), "err");
        // Row 1337: a wipe that failed after it was accepted leaves the app offline; one refused before that changed nothing. Read, never assumed.
        try {
          const nm = await api("/api/system/network");
          _paintNetwork(nm.online);
          if (nm.online === false) toast(t("Offline — every new network request is refused. One in-flight request may finish."), "err");
        } catch (_e) { /* the server does not answer: nothing is claimed about it */ }
      }
    }

    // The panic wipe's result and the free-space overwrites run under it (row 366(c)): one render, kept for a language switch.
    let _panicPaint = null;
    let _panicScrubs = [];
    let _panicOverwriting = false;  // shown in place of the buttons for as long as an overwrite runs
    // One free-space overwrite's result, as HTML. Pure, translated where it is called, so a redraw follows a switch.
    function _panicScrubHtml(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tfw = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf
        : ((str, vars) => str.replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m));
      // The size through the one localised writer (Y9): "MiB" was English in every
      // locale and the only binary-prefixed unit the app printed anywhere.
      // R805 (c): when no folder on the drive that held the data could be used, nothing was overwritten, and it says why, never "overwritten".
      const notDone = {
        other_drive: "Free disk space was not overwritten: the folder above the erased data folder is on another drive, so writing there would not reach the erased data.",
        drive_unread: "Free disk space was not overwritten: the app could not tell which drive held the erased data folder.",
        no_folder: "Free disk space was not overwritten: no folder on the drive that held the data could be used for it.",
        nothing_written: "Free disk space was not overwritten: nothing could be written on the drive that held the data, which may already be full.",
        // R809: the marked data drive is not there (or another drive is at its place): nothing was written at its path.
        drive_absent: "Free disk space was not overwritten: no folder on the drive that held the data could be used for it.",
      }[r.scrub_not_done];
      if (r.scrub_not_done) {
        return `<div class="card-caveat" style="margin-top:6px">${esc(t(notDone || "Free disk space was not overwritten: no folder on the drive that held the data could be used for it."))}</div>`;
      }
      return `<div class="hint" style="margin-top:6px"><span class="pill warn">${esc(t("overwritten"))}</span> ` +
        `${esc(String(r.passes))}× — ${esc(_fmtBytes(r.bytes_written || 0))}. <span class="muted">${esc(t(r.limit || ""))}</span></div>` +
        (Number(r.asked) > Number(r.passes) ? `<div class="card-caveat">${esc(tfw("Passes that wrote something: {done} of {asked}.", {done: fmtNum(Number(r.passes), 0), asked: fmtNum(Number(r.asked), 0)}))}</div>` : "") +
        (r.library_elsewhere === true ? `<div class="card-caveat">${esc(t("The library file was on another drive, which this overwrite did not reach."))}</div>` : "") +
        // Row 1627: blocks of files the app still held open were not free, so this overwrite did not reach them
        (Number(r.files_still_open) > 0 ? `<div class="card-caveat">${esc(t("The app still had some erased files open, so their disk space was not overwritten. Run the overwrite again in a minute."))}</div>` : "") +
        // R805 (c)4: the folder is now outside the data folder, so it is shown as the plain path it is.
        (r.scrub_folder_left
          ? `<div class="card-caveat">${esc(tfw("The overwrite could not remove all its temporary files from {path}: remove that folder by hand.", { path: "\u0001path\u0002" })).replace("\u0001path\u0002", () => `<bdi translate="no">${esc(String(r.scrub_folder_left))}</bdi>`)}</div>`
          : "") +
        (r.scrub_folder
          ? `<div class="hint">${esc(tfw("The overwrite wrote its temporary files in {path} and removed them. It left {reserve} of free space unwritten so the disk would not fill completely; anything in that part was not overwritten.", { path: "\u0001path\u0002", reserve: _fmtBytes(r.reserve_bytes || 0) })).replace("\u0001path\u0002", () => `<bdi translate="no">${esc(String(r.scrub_folder))}</bdi>`)}</div>`
          : "");
    }

    // Row 1034 (R1032): the panic wipe and the uninstall are accepted only from the app's own page: an Origin naming this
    // server (the browser sends it) and the per-start token, read afresh each time (a restart makes a new one). The token
    // travels in a header, never in a URL, and nothing here stores or logs it.
    async function _wipeHeaders() {
      const r = await api("/api/legal/action-token");
      return {"Content-Type": "application/json", [(r && r.header) || "X-OO-Action-Token"]: (r && r.token) || ""};
    }

    // Row 1627: the wiped app's page stays for the result and its overwrite, so what the other pages showed (articles, searches, lists)
    // goes from them here. Nothing is asked of the server any more (app-core.js api()), so nothing draws them again.
    function _clearWipedPages() {
      const choice = $("uninstall-passes"); if (choice) choice.style.display = "none";  // the overwrite is now the wipe result's own (_uninstallSel sends none)
      const keep = $("uninstall-panel");  // the result, its overwrite and the uninstall: all that still works
      for (const el of document.querySelectorAll("#main > .tab-page, dialog, #simple-root")) {
        if (el.tagName === "DIALOG" && el.open) el.close();
        const p = document.createElement("p");
        p.className = "muted";
        // English on purpose: the page translates a new text itself, and again at each language switch (i18n.js).
        p.textContent = "The app's pages were cleared after the wipe. When you are done, close every tab and window of the app: they may still hold in memory what they showed.";
        el.replaceChildren(p, ...(keep && el.contains(keep) ? [keep] : []));
      }
      // Outside the pages: the task manager's lists, the last host fetched, the palette's results, the last hover text.
      for (const el of document.querySelectorAll("#jobs-body, .tm-panel > div, #activity-host, #pal-list, #oo-tip")) el.replaceChildren();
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

    // Phase 2 of the panic flow: the full free-space overwrite (rows 1579, 1627). passes is 1 / 3 / 8 (Single / Triple / Octuple).
    async function secureErase(passes) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("panic-result");
      // The request below carries confirm:true itself, so the person's yes has to be asked HERE: the
      // only prompt before this was in panicWipe, which the Single/Triple/Octuple buttons outlive
      // (audit A-011).
      if (!confirm(t("Overwrite all free disk space on this machine? This cannot be undone and can take several hours on a large disk."))) return;
      try {
        toast(t("Running full overwrite… this can take a while."), "warn");
        _panicOverwriting = true;
        if (box && _panicPaint) ooLiveHtml(box, _panicPaint);
        const headers = await _wipeHeaders();
        const ask = (body) => api("/api/safety/secure-erase", {method: "POST", headers, body: JSON.stringify(body)});
        const r = {...await ooOverwriteAnswer(ask, passes), asked: passes};
        _panicOverwriting = false;
        // Row 366(c): listed under the wipe's result and drawn by its render, so it follows a language switch with it.
        if (box) {
          _panicScrubs.push(r);
          // Every value is escaped where _panicScrubHtml writes it; the wipe's own render when there is one.
          ooLiveHtml(box, _panicPaint || (() => _panicScrubs.map(_panicScrubHtml).join("")));
        }
        toast(r.scrub_not_done ? t("Free disk space was not overwritten. Restart the app.") : t("Full overwrite complete. Restart the app."), "warn");
      } catch (e) {
        _panicOverwriting = false;
        if (box && _panicPaint) ooLiveHtml(box, _panicPaint);
        toast(_failMsg("Full overwrite failed: {error}", e), "err");
      }
    }

    // Resolve {mode, remove_folder, wipe_data, passes} from the picker. Data is removed
    // only in 'secure' or an explicit 'custom' opt-in — never minimal/full (maintainer-
    // ruled). passes (1/3/8, or null for crypto-erase only) mirrors the post-panic
    // optional full-overwrite offer — parity between the two data-destroying flows.
    function _uninstallSel() {
      const mode = (($("uninstall-mode") || {}).value) || "minimal";
      const remove_folder = mode === "custom"
        ? !!(($("uninstall-folder") || {}).checked)
        : (mode === "full" || mode === "secure");
      const wipe_data = mode === "custom"
        ? !!(($("uninstall-data") || {}).checked)
        : (mode === "secure");
      const passesRaw = (($("uninstall-passes-select") || {}).value) || "";
      const passes = (wipe_data && passesRaw && !window._ooWiped) ? parseInt(passesRaw, 10) : null;
      // R1208: the box for a library outside the data folder counts only while it is shown, for the path the page named with it.
      const wipe_library = wipe_data && _uninstallLibPath && ($("uninstall-library") || {}).checked ? _uninstallLibPath : "";
      return {mode, remove_folder, wipe_data, wipe_library, passes};
    }
    let _uninstallLibPath = "";   // the library outside the data folder that the box is for, as the last preview named it
    const _uninstallPlanUrl = (sel) => `/api/safety/uninstall/plan?mode=${encodeURIComponent(sel.mode)}&remove_folder=${sel.remove_folder}&wipe_data=${sel.wipe_data}&wipe_library=${!!sel.wipe_library}`;
    function _offerUninstallLibrary(p) {   // shown only when that library can be erased; hidden, it is unticked: off by default each time
      const lib = p && p.library, path = lib && lib.can_erase && lib.path || "";
      const box = $("uninstall-library-box"), tick = $("uninstall-library");
      if (box) box.style.display = path ? "" : "none";
      if (tick && path !== _uninstallLibPath) tick.checked = false;
      _uninstallLibPath = path;
    }

    // Show the Customize checkboxes + a live preview of the EXACT paths a mode removes
    // (informed consent before anything irreversible). Deletes nothing — GET only.
    async function onUninstallMode() {
      const sel = _uninstallSel();
      const cust = $("uninstall-custom"); if (cust) cust.style.display = sel.mode === "custom" ? "" : "none";
      const pdiv = $("uninstall-passes"); if (pdiv) pdiv.style.display = sel.wipe_data && !window._ooWiped ? "" : "none";  // after a wipe the overwrite is offered with the wipe's result: the uninstall sends none
      const box = $("uninstall-preview"); if (!box) return;
      try {
        const p = await api(_uninstallPlanUrl(sel));
        _offerUninstallLibrary(p);
        // Row 501: drawn through ooLiveHtml from the SAME plan, so a language switch redraws it (no re-fetch).
        ooLiveHtml(box, () => _uninstallPreviewHtml(p));
      } catch (e) { _offerUninstallLibrary(null); ooLiveHtml(box, null); box.textContent = ""; }
    }

    // Row 1288: why the app folder asked for is kept (src/safety/uninstall.py NOTE_APP_FOLDER_REFUSED, the same keys).
    const _APP_FOLDER_REFUSED = {
      python_packages: "The app folder {path} is kept: it is, or holds, a Python packages folder that other programs use too (the app was installed with pip). To remove the app there, run: pip uninstall open-omniscience",
      installed_packages: "The app folder {path} is kept: Python packages were installed straight into it (it holds their .dist-info folders), so other programs may use what is in it.",
      interpreter_folder: "The app folder {path} is kept: it sits inside a Python installation's folder, or holds a Python environment other than its own .venv, so it is not deleted.",
      home: "The app folder {path} is kept: it is, or holds, your home folder.",
      root: "The app folder {path} is kept: it is the root of a drive or of the file system.",
      links_unread: "{path} is kept: the links in your data folder could not all be checked, so some of your data may be inside it. You can try again later.",
      not_identified: "The app folder {path} is kept: it could not be identified as this app's own install folder, so it is not deleted.",
    };
    // Row 1289: what the removal keeps at a device boundary (src/safety/uninstall.py NOTE_BOUNDARY_KEPT, the same keys).
    const _BOUNDARY_KEPT = {
      other_device: "{path} is on another disk or file system: it is kept, untouched (the uninstall never crosses into another disk).",
      mount_point: "{path} is a mount point: it is kept, untouched (the uninstall never crosses into another disk).",
      reparse_point: "{path} is a junction or another reparse point: it is kept, untouched (the uninstall never crosses into another disk).",
      links_unread: "{path} is kept: the links in your data folder could not all be checked, so some of your data may be inside it. You can try again later.",
      unreadable: "{path} could not be looked at: it is kept, untouched.",
      holds_wiped: "{path} is on another disk or is a mount point, and holds your data folder or columnar store: those are wiped as planned, and everything else in it is kept, untouched.",
    };
    // Row 1499: a library outside the data folder (src/safety/uninstall_library.py, held together by a test).
    const _LIBRARY_LINES = {
      erase: "Your library file {path} is outside the data folder: it and its log files will be overwritten and deleted too.",
      keep: "Your library file {path} is outside the data folder and is kept.",
      not_ticked: "Your library file {path} is outside the data folder and will NOT be erased, because this was not asked for. You can delete the file by hand.",
      not_opened: "Your library file {path} is outside the data folder and will NOT be erased: the app has not opened it since it started, so it cannot confirm that this is your library. Unlock the app and try again, or delete the file by hand.",
      other_name: "Your library file {path} is outside the data folder and will NOT be erased: it also has another name on the disk (a hard link), and your articles would stay readable under that name. Delete the file by hand under each of its names.",
      not_found: "The library file {path} was not found or could not be looked at, so it will NOT be erased. If it is on a drive that is not connected, connect the drive, start the app again and come back here, or delete the file by hand.",
      venv_kept: "Your library file {path} is inside the app's .venv folder: that folder is kept, with everything in it.",
      not_local: "Your library is not a file on this computer (DATABASE_URL names a database server): this uninstall does not erase it.",
      not_known: "The app could not find out where its library file is: if it is outside the data folder, it will NOT be erased.",
    };
    // R1208: the data is wiped and a file of the library is not, or may not be: "your data will be overwritten" is then never said.
    const _DATA_BUT_LIBRARY = "The app's files and keys in the data folder {path} will be overwritten and deleted (irreversible), but not every file of your library will be: see below.";
    const _VENV_DATA = "The virtualenv {path} is kept: some of your data is inside it.";   // row 1506; a library kept with the data says it itself
    const _uninstallVenvData = (p) => p.venv_data && !(p.library && p.library.why === "venv_kept") ? p.venv_data : null;
    const _uninstallLibraryLeft = (p) => !!(p && p.wipe_data && p.library && (p.library.what === "not_erased" || p.library.copies.length));
    function _uninstallLibraryParts(p, tf2) {   // the same sentences for the confirm, as plain text (row 1506: named where the question is asked)
      const lib = p.library, out = _uninstallVenvData(p) ? [tf2(_VENV_DATA, { path: p.venv_data })] : [];
      if (!p.app_folder_kept) for (const k of p.kept_inside || []) {   // row 1652: a file a link in the data folder leads to
        if (k.what === "linked") out.push(tf2(k.library_erased
          ? "The folder {path} is inside the app folder and is kept, except your library file, which is erased: the rest of the app folder is deleted around it."
          : "Your data at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.", { path: k.path }));
      }
      if (!lib) return out;
      const inside = !p.app_folder_kept && (p.kept_inside || []).some((k) => k.what === "library");
      if (inside) out.push(tf2("Your library file {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.", { path: lib.path }));
      if (lib.what !== "copies" && !(lib.what === "keep" && inside)) out.push(tf2(_LIBRARY_LINES[lib.why || lib.what], { path: lib.path }));
      if (p.wipe_data && lib.copies.length) {
        out.push(tf2("Copies of your library beside {path} will NOT be erased: {n}. The uninstall log names them.", { path: lib.path, n: fmtNum(lib.copies.length, 0) }));
      }
      return out;
    }
    // Row 1751 (R1271): what no backup holds, and its files in the data folder. The same list stands in index.html (the page and the
    // export dialog) and unlock.js; tests/test_not_in_backup_row1751.py holds the lists together.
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
    const _WIPE_NOT_IN_BACKUP = "A backup does not hold these eight things, and this wipe erases them. To keep them, close the app first and copy them from the data folder. The copies are not encrypted (only the anchor book may be):";
    function _notInBackupHtml(lead, t) {
      return `<div class="card-caveat" style="margin-top:6px">${esc(t(lead))}<ul style="margin:4px 0;padding-inline-start:18px">`
        + _NOT_IN_BACKUP.map(([what, file]) => `<li>${esc(t(what))} — <code dir="ltr" translate="no">${esc(file)}</code></li>`).join("") + "</ul></div>";
    }
    function _notInBackupText(lead, t) {   // for a confirm box, which holds plain text only
      return t(lead) + "\n" + _NOT_IN_BACKUP.map(([what, file]) => `- ${t(what)}: ${file}`).join("\n");
    }

    function _uninstallPreviewHtml(p) {
      // Rows 499/501 (R861 e): every sentence is keyed and says what WILL be done; a folder rides as a value, isolated so a
      // right-to-left line cannot reorder it (R835), and the caveat never says "encrypted" or "destroyed" in advance.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tfp = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const withPath = (key, path, more) => esc(tfp(key, { ...more, path: "\u0000" })).replace("\u0000",
        () => `<bdi translate="no" dir="ltr"><code>${esc(String(path || ""))}</code></bdi>`);  // a function: "$&" in a folder name stays text
      const nL = (p.launchers || []).length;
      const lines = [
        // row 1288: a .venv that is there but kept is said, with why, never "No virtualenv found."
        // row 1289: a venv on another disk or at a mount point is named below with the other items kept untouched
        p.venv_boundary || (p.library && p.library.why === "venv_kept") ? null : (p.venv || p.venv_in_folder) ? esc(t("Will remove the virtualenv.")) : p.venv_kept ? withPath("The virtualenv {path} is kept: the folder it is in is not the app's own install folder.", p.venv_kept)
          : p.venv_data ? withPath(_VENV_DATA, p.venv_data)
          : p.venv_link ? withPath("{path} is a link: the virtualenv it points to is not removed.", p.venv_link) : esc(t("No virtualenv found.")),
        esc(nL === 0 ? t("No desktop launchers found.")
          : nL === 1 ? tfp("Will remove {n} desktop launcher.", { n: fmtNum(1, 0) })
            : tfp("Will remove {n} desktop launchers.", { n: fmtNum(nL, 0) })),
      ];
      if (p.app_folder && p.app_folder_kept) {   // row 524 (R867 c): no folder handle can remove the rest around the data
        lines.push(`<strong>${withPath("The app folder {path} is kept: your data is inside it, and this system cannot delete the rest of it safely.", p.app_folder)}</strong>`);
      } else if (p.app_folder) lines.push(withPath("Will delete the app folder {path}.", p.app_folder));
      // Row 1288: the folder asked for is kept when it is not positively the app's own install (a pip install's packages folder)
      const refused = p.app_folder_refused && _APP_FOLDER_REFUSED[p.app_folder_refused.why];
      if (refused) lines.push(`<strong>${withPath(refused, p.app_folder_refused.path)}</strong>`);
      if (p.wipe_data_dir) lines.push(`<strong>${withPath(_uninstallLibraryLeft(p) ? _DATA_BUT_LIBRARY : "Will overwrite and delete your data and keys at {path}.", p.wipe_data_dir)}</strong>`);
      for (const w of (Array.isArray(p.also_wiped) ? p.also_wiped : [])) lines.push(`<strong>${withPath("Will overwrite and delete your data and keys at {path}.", w)}</strong>`);
      // Row 524 (R867): a data folder or columnar store inside the app folder is kept, and the line says where, before confirming.
      const inside = Array.isArray(p.kept_inside) && !p.app_folder_kept ? p.kept_inside : [];
      const dataInside = inside.some((k) => k.what === "data" && k.path === p.data_dir);
      if (!p.wipe_data_dir && p.data_dir && !dataInside) lines.push(withPath("Your data at {path} is kept.", p.data_dir));
      const lib = p.library, libInside = inside.some((k) => k.what === "library");
      if (lib && lib.what !== "copies" && !(lib.what === "keep" && libInside)) lines.push(`<strong>${withPath(_LIBRARY_LINES[lib.why || lib.what], lib.path)}</strong>`);
      if (lib && p.wipe_data && lib.copies.length) {
        lines.push(`<strong>${withPath("Copies of your library beside {path} will NOT be erased: {n}. The uninstall log names them.", lib.path, { n: fmtNum(lib.copies.length, 0) })}</strong>`);
      }
      for (const [f, erased] of (lib && lib.files || []).slice(0, 24)) lines.push(`<br>${withPath(erased ? "Will be erased: {path}" : "Not erased, still at {path}", f)}`);   // R1208: each file
      if (lib && (lib.files || []).length) lines.push("<br>");
      for (const k of inside) {
        lines.push(`<strong>${withPath(k.wiped
          ? "The folder {path} inside the app folder is kept after the wipe, with anything in it the app did not write: the rest of the app folder is deleted around it."
          : k.library_erased
          ? "The folder {path} is inside the app folder and is kept, except your library file, which is erased: the rest of the app folder is deleted around it."
          : k.what === "library"
          ? "Your library file {path} is inside the app folder and is kept: the rest of the app folder is deleted around it."
          : k.what === "store"
          ? "Your columnar store at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it."
          : "Your data at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.", k.path)}</strong>`);
      }
      // Row 1289 (R1135): what the removal keeps because it never crosses into another disk, a mount point or a junction.
      for (const b of (Array.isArray(p.boundary_kept) ? p.boundary_kept : [])) {
        if (_BOUNDARY_KEPT[b.why]) lines.push(`<strong>${withPath(_BOUNDARY_KEPT[b.why], b.path)}</strong>`);
      }
      if (p.boundary_more) lines.push(esc(tfp("Other such items kept untouched: {n}. The uninstall log names them.", { n: fmtNum(p.boundary_more, 0) })));
      if (p.boundary_checked === false) lines.push(esc(t("Not every folder could be checked now: anything on another disk, a mount point or a junction found when the uninstall runs is kept untouched, and the uninstall log names it.")));
      let html = lines.filter((x) => x !== null).join(" ");
      if (p.wipe_data_dir && Array.isArray(p.overwrite_limit_parts)) {
        html += ` <span class="muted">${esc(p.overwrite_limit_parts.map((x) => tfp(x.i18n, x.vars || {})).join(" "))}</span>`;
      }
      html += ` <span class="muted">${withPath("An uninstall log is written to {path}.", p.audit_log)}</span>`;
      if (p.wipe_data_dir && !window._ooWiped) html += _notInBackupHtml(_WIPE_NOT_IN_BACKUP, t);
      return html;
    }

    // Offer a backup before a destructive uninstall (maintainer-asked). Reuses the
    // encrypted-backup endpoint; downloads the .ooenc, then the user re-clicks Uninstall
    // (we never run the uninstall while a backup is still streaming from this server).

    async function uninstallApp() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sel = _uninstallSel();
      // Row 1288: the confirm never says a folder or the virtualenv goes when the plan keeps it: the plan is read again here (the
      // preview may be stale) and its reasons said in it; when it cannot be read the confirm says only what the server does in
      // every case.
      let plan = null;
      try { plan = await api(_uninstallPlanUrl(sel)); }
      catch (_e) { plan = null; }
      // R1208: a wipe is asked for only with what it takes and leaves said here, and a library outside the data folder only at the path
      // its box was ticked for: with no plan, or another path since, nothing is asked and the preview is drawn again.
      // After a panic wipe the app counts as locked and gives no plan, and what the mode would wipe is gone already: the server's own rules hold,
      // as on the lock screen.
      if (sel.wipe_data && ((!plan && !window._ooWiped) || (sel.wipe_library && !(plan && plan.library && plan.library.what === "erase" && plan.library.path === sel.wipe_library)))) {
        ooLive($("uninstall-result"), () => ((window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s))("What would be removed could not be read, or has changed since it was shown. Nothing was removed: check the preview and try again."));
        onUninstallMode();
        return;
      }
      const tfr = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const wipes = _uninstallLibraryLeft(plan) && plan.wipe_data_dir ? tfr(_DATA_BUT_LIBRARY, { path: plan.wipe_data_dir }) : null;
      // Only the data-wiping modes risk losing the corpus — offer a backup there first.
      // Row 366(c): every line in the operator's language; the typed words stay the literal ASCII WIPE / UNINSTALL.
      if (sel.wipe_data && !window._ooWiped) {
        const backFirst = confirm((wipes ? [wipes, ..._uninstallLibraryParts(plan, tfr)].join("\n\n") : t("This mode WIPES your data and keys — IRREVERSIBLE.")) + "\n\n" +
          _notInBackupText(_WIPE_NOT_IN_BACKUP, t) + "\n\n" +
          t("Create an encrypted backup first?") + "\n\n" + t("OK = back up now (then click Uninstall again)") + "\n" +
          t("Cancel = continue WITHOUT a backup"));
        if (backFirst) { openUnifiedExport(); return; }
      }
      if (plan && plan.removable === false) {
        // Row 1288: nothing would go: said with its reasons, as the server says it, and no confirm asks to go ahead with it.
        const say = () => {   // computed at each render, so a language switch says it again in the new language (ooLive)
          const kept = plan.app_folder_refused || plan.install_refused;
          const why = kept && _APP_FOLDER_REFUSED[kept.why];
          const parts = (why || plan.venv_kept || plan.venv_link || plan.venv_boundary || plan.venv_data || plan.folder_holds_data) ? [t("Nothing will be removed.")]
            : [t("Nothing to remove (no virtualenv or launchers found). Delete the app folder manually if needed.")];
          if (why) parts.push(tfr(why, { path: kept.path }));
          if (plan.venv_kept) parts.push(tfr("The virtualenv {path} is kept: the folder it is in is not the app's own install folder.", { path: plan.venv_kept }));
          if (plan.venv_link) parts.push(tfr("{path} is a link: the virtualenv it points to is not removed.", { path: plan.venv_link }));
          // row 1289: a venv on another disk or at a mount point, kept untouched, said with why
          const vb = plan.venv_boundary && (plan.boundary_kept || []).find((b) => b.path === plan.venv_boundary);
          if (vb && _BOUNDARY_KEPT[vb.why]) parts.push(tfr(_BOUNDARY_KEPT[vb.why], { path: vb.path }));
          parts.push(..._uninstallLibraryParts(plan, tfr));
          return parts.join(" ");
        };
        ooLive($("uninstall-result"), say);
        return;
      }
      let msg = !plan ? t("UNINSTALL: remove the desktop launchers and the virtualenv if it is the app's own, then stop the server.")
        : (plan.venv_kept || plan.venv_link || plan.venv_boundary || plan.venv_data) ? t("UNINSTALL: remove the desktop launchers, then stop the server.")
        : t("UNINSTALL: remove the virtualenv and desktop launchers, then stop the server.");
      if (sel.remove_folder) {
        let folderLine = t("Also delete the app folder.");
        const why = plan && plan.app_folder_refused && _APP_FOLDER_REFUSED[plan.app_folder_refused.why];
        if (!plan) folderLine = t("The app folder is deleted only if it is the app's own install folder.");
        else if (why) { const where = plan.app_folder_refused.path; folderLine = t(why).replace("{path}", () => where); }
        msg += "\n" + folderLine;
      }
      if (sel.wipe_data) msg += "\n" + (wipes || t("Also WIPE your data and keys — IRREVERSIBLE.")) + "\n\n" + t("Your browser's own history and cache are outside the app's reach: its history keeps the addresses of the pages you opened here, searches included, and versions up to 0.6.0 also let its cache keep the articles you read. Clear them in your browser (Clear browsing data: browsing history and cached files).");
      else msg += "\n" + t("Your data is KEPT.");
      if (plan) for (const line of _uninstallLibraryParts(plan, tfr)) msg += "\n\n" + line;   // row 1506
      if (!confirm(msg + "\n\n" + t("Continue?"))) return;
      const want = sel.wipe_data ? "WIPE" : "UNINSTALL";
      if (prompt(want === "WIPE" ? t("To confirm, type WIPE in capitals:") : t("To confirm, type UNINSTALL in capitals:")) !== want) {
        toast(t("Uninstall cancelled."), "err"); return; }
      try {
        const r = await api("/api/safety/uninstall", {method: "POST", headers: await _wipeHeaders(),
          body: JSON.stringify({confirm: true, mode: sel.mode,
            remove_folder: sel.remove_folder, wipe_data: sel.wipe_data, wipe_library: sel.wipe_library, passes: sel.passes})});
        // Row 499 (R861 e): the server sends its note as keyed sentences (note_parts), so it is translated and follows a language
        // switch (ooLive, row 366(c)); the path rides as a value. An older server's English note is shown as it said it.
        const tfu = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
        const noteText = () => (Array.isArray(r.note_parts) && r.note_parts.length)
          ? r.note_parts.map((p) => tfu(p.i18n, p.vars || {})).join(" ") : (r.note || "");
        if (!r.scheduled) { ooLive($("uninstall-result"), () => noteText() || t("Nothing to remove.")); return; }
        if (sel.wipe_data) _wipePageStorage();   // row 1027: the data is going, and what this page kept in the browser with it
        ooLiveHtml($("uninstall-result"), () =>
          `<span class="pill warn">${esc(t("uninstalling"))}</span> ${esc(noteText())}`);
        toast(t("Uninstalling — the app is stopping."), "warn");
        // The server is about to SIGTERM itself; replace the whole UI with a terminal
        // screen so the user can't keep clicking dead tabs, and try to close the tab
        // (best-effort — browsers only close script-opened tabs). Maintainer 2026-06-21.
        _terminalOverlay(
          t("Open Omniscience has been uninstalled and the app has stopped. You can close this window."),
          {tryClose: true});
      } catch (e) { toast(_failMsg("Uninstall failed: {error}", { message: t(String((e && e.message) || e)) }), "err"); }
    }

    // -- First-run onboarding (empty corpus) -------------------------------- //
    // The guided wizard is the first-run entry (maintainer-ruled 2026-06-13). The
    // old "corpus is empty" bubble was RETIRED (2026-06-17): sources auto-seed on
    // boot and the background collector runs continuously once online (only airplane
    // stops it), so an empty corpus needs no manual seed/ingest prompt — just the
    // one-time guide. A returning empty user (guide done) sees the briefing's honest
    // empty state, never a banner.
    async function checkEmptyCorpus() {
      try {
        const s = await api("/api/database/stats");
        if (!(s.counts && s.counts.articles === 0 && !guideDone())) return;
        // One first-run dialog at a time, in one order: the Wikipedia wizard the fresh-corpus
        // hand-off asked for first, this guide when it closes (U8, see wikiWizardPending).
        if (typeof wikiWizardPending === "function" && wikiWizardPending()) {
          $("wiki-wizard").addEventListener("close", () => { if (!guideDone()) openGuide(); }, { once: true });
        } else openGuide();
      } catch (e) { /* stats unavailable -> no banner */ }
    }

    async function firstRun(btn) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!await ensureOnline(t9("Start a collection pass (RSS, crawl, markets, watched Wikipedia pages)"))) return;
      if (btn) btn.disabled = true;
      // The visible #onboard bubble was retired (2026-06-17); firstRun() stays as a
      // programmatic seed+collect helper that still consents first (ensureOnline,
      // above). Its status writes no-op safely when the card element is absent.
      const st = $("onboard-status") || {};
      try {
        const stats = await api("/api/database/stats");
        if (!stats.counts || stats.counts.sources === 0) {
          st.textContent = "Seeding curated sources…";
          await api("/api/sources/seed-defaults", {method: "POST"});
        }
        st.textContent = "Importing market data (official price feeds)…";
        await api("/api/markets/feeds/import-all", {method: "POST"}).catch(() => null);
        st.textContent = "Running a first news ingestion (bounded; may take a moment)…";
        // Asked again after the seed and the import: the app may have been sent offline since (row 1337). Online still, it asks nothing.
        if (!await ensureOnline(t9("Start a collection pass (RSS, crawl, markets, watched Wikipedia pages)"))) { st.textContent = ""; if (btn) btn.disabled = false; return; }
        await api("/api/scheduler/run-now", {method: "POST"});
        let n = 0;
        const poll = setInterval(async () => {
          const s = await api("/api/database/stats").catch(() => null);
          const arts = s && s.counts ? s.counts.articles : 0;
          st.textContent = `Ingesting… ${arts} article(s) so far.`;
          if (arts > 0 || ++n > 40) {
            clearInterval(poll);
            if (arts > 0) { st.innerHTML = `<span class="pill ok">done</span> ${arts} article(s) ingested.`;
              setTimeout(() => { const ob = $("onboard"); if (ob) ob.style.display = "none"; }, 2500); doSearch({refresh: true}); loadDbStats && loadDbStats(); }
            else st.textContent = "No articles yet — check the Sources tab and the scheduler's last run.";
            btn.disabled = false;
          }
        }, 2000);
      } catch (e) { st.textContent = _failMsg("First run failed: {error}", e); btn.disabled = false; }
    }

    // -- Database tab ------------------------------------------------------- //
    // Tween a stat number from its current value to `to` (ease-in-out) so the
    // database visibly "grows" on each poll. Cosmetic only — the value is real.
    // Every frame goes through fmtNum, the intermediate ones too (W17): the browser's
    // locale drew "6,402" under a French UI for the 600 ms of the tween.
    function animateCount(el, to) {
      to = Math.round(to || 0);
      const from = parseInt(el.dataset.v || "0", 10) || 0;
      if (from === to) { el.dataset.v = to; el.textContent = fmtNum(to, 0); return; }
      const start = performance.now(), dur = 600;
      function step(t) {
        const k = Math.min(1, (t - start) / dur);
        const eased = 0.5 - 0.5 * Math.cos(k * Math.PI);
        el.textContent = fmtNum(Math.round(from + (to - from) * eased), 0);
        if (k < 1) requestAnimationFrame(step); else el.dataset.v = to;
      }
      requestAnimationFrame(step);
    }

    // -- Live language switch: the import dialog's INTERPOLATED surfaces ----- //
    // The recorded frozen-locale bug class (Lead card titles 2026-07, the Composition
    // figures 2026-08, and the same again here): the i18n DOM walker re-translates a
    // text node whose content is still an exact KEY, but an already-interpolated
    // OOI18N.tf() string -- "once every 3 backups", "24 articles" -- is no longer a key
    // and stays in whatever locale first rendered it. Every surface this slice adds is
    // built that way, and the chain that would repaint them STOPS at a terminal state,
    // so after a finished import nothing re-renders them at all.
    //
    // MEASURED, not assumed: the 2026-09-16 Chromium sweep screenshotted the dialog in
    // fr, ar and zh and found the checkpoint sentence still reading "Verified and
    // written to your corpus once every 3 backups" in all three -- a caveat about
    // durability, which the informed-consent non-negotiable says is the one thing that
    // may never reach an operator in a language they did not choose.
    //
    // Re-renders from the SAME facts (the last status, the cached re-index read), never
    // re-fetches: a language switch is not a reason to touch the network or the queue.
    document.addEventListener("oo:langchange", () => {
      const dlg = document.getElementById("ux-import");
      if (dlg && dlg.open) {
        try { _uxImPaintChecklist(); } catch (_e) {}  // row 366: the scan's checklist, every tick kept
        try { _uxImCheckpointNote(); } catch (_e) {}
        try { _uxImLastLine(); } catch (_e) {}
        try {
          if (_uxImLastStatus) {
            const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
            const tf = (window.OOI18N && OOI18N.tf)
              ? OOI18N.tf
              : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
            // The SAME picture it was showing: a fresh page stays fresh (R1).
            if (_uxImView === "fresh") {
              _uxImRenderFresh(_uxImLastStatus, _uxImRx, t, tf);
            } else {
              // The WHOLE run view (2026-09-26 leftovers, Y6), not only its stage rows and
              // statements: the header ("4/4 imported") and the per-backup rows ("— Done ·
              // 4s") are drawn by the same renderer, and once the run was over nothing drew
              // them again, so they stayed in the language the run ended in.
              _uxImRenderQueue(_uxImLastStatus);
            }
          }
        } catch (_e) {}
        // ...and the result block under it, from the arguments it was drawn with. Only
        // while it is still on screen: a scan or a new run empties it on purpose.
        try {
          const sh = document.getElementById("ux-imp-summary");
          if (_uxImSummaryArgs && sh && sh.innerHTML.trim()) {
            _renderImportSummary(sh, _uxImSummaryArgs.summaries, _uxImSummaryArgs.run);
          }
        } catch (_e) {}
      }
      // The history list is the same shape, one surface over. Only if it has rendered.
      try {
        const h = document.getElementById("imp-history");
        if (h && h.innerHTML.trim() && typeof loadImportHistory === "function") loadImportHistory();
      } catch (_e) {}
    });

