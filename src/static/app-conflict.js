// The conflict lane (row 1149, 0.8 row A, S08-01 S1): what the library holds of UCDP's event data (local read), the one
// click that fetches a release file from ucdp.uu.se (egress), and the import of a file the person downloaded (no egress).
// Open Omniscience - GPL-3.0-or-later. The status read makes no request and is NOT consent-gated; each fetch passes the ONE
// network consent (invariant #14) and sends consent:true, because the endpoint refuses without it (#14f). The import sends
// nothing, so it is never consent-gated and works in airplane mode. Every line is built here from keyed sentences and the
// server's counts and fixed tokens: no server sentence is printed raw (row 206).
(function () {
  "use strict";
  let _wired = false;
  function _t(s) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s; }
  function _tf(s, v) {
    if (window.OOI18N && OOI18N.tf) return OOI18N.tf(s, v);
    return s.replace(/\{(\w+)\}/g, (_m, k) => (k in v ? String(v[k]) : _m));
  }

  function _name(ds) { return ds === "candidate" ? _t("Candidate (preliminary)") : _t("GED (final)"); }

  //: Why a load stored nothing, from the server's fixed token (src/conflict/fetch.py FAILURE_REASONS).
  function _why(reason) {
    return {
      kill_switch: _t("Refused: airplane mode was on."),
      robots_disallowed: _t("Refused: ucdp.uu.se's robots.txt does not allow this file."),
      robots_unreadable: _t("Refused: ucdp.uu.se's robots.txt could not be read, so nothing was downloaded."),
      not_found: _t("ucdp.uu.se has no file at this release's address. Nothing else was tried; import the file yourself instead."),
      http_error: _t("ucdp.uu.se answered with an error. Nothing was stored."),
      wrong_content_type: _t("ucdp.uu.se sent something that is not a release file. Nothing was stored."),
      wrong_version: _t("The file is not the release this app asked for. Nothing was stored."),
      not_a_release: _t("The file is not a UCDP GED or Candidate release. Nothing was stored."),
      too_large: _t("The file is larger than a UCDP release can be here. Nothing was stored."),
      empty_release: _t("The file held no event that could be read. Whatever was held before is unchanged."),
      redirected: _t("ucdp.uu.se sent this release's address to another one, and it was not followed. Nothing was read or stored."),
      protected_mode: _t("Stopped: protected mode is on with no usable proxy, protected mode or its proxy changed during the download, or the safety settings could not be read, so nothing more was sent."),
      network: _t("The download failed (network). Nothing was stored."),
      stopped: _t("Stopped before the end, as asked. Whatever was held before is unchanged."),
      other: _t("The load failed. Whatever was held before is unchanged."),
    }[reason] || _t("The load failed. Whatever was held before is unchanged.");
  }

  //: A past failure in the active language: a removal's own sentence (row 1152), else the load's reason.
  function _whyFor(last) {
    return last.origin === "remove" ? _t("The removal failed. Nothing was removed.") : _why(last.reason);
  }

  //: UCDP versions compared as numbers (store.version_key): 26.0.10 after 26.0.9, 26.1 after every 26.0.x.
  function _newer(a, b) {
    const x = String(a).split(".").map(Number), y = String(b).split(".").map(Number);
    for (let i = 0; i < Math.max(x.length, y.length); i++) {
      const p = x[i] || 0, q = y[i] || 0;
      if (p !== q) return p > q;
    }
    return false;
  }

  //: R1098: what a confirm named as held, as the server checks it ("none" or "<version>:<events>").
  function _heldRef(d) { return d && d.held ? d.version + ":" + (d.events || 0) : "none"; }

  //: The status as it is now, so a confirm never names what an older read said was held.
  async function _freshStatus() {
    try { _lastStatus = await api("/api/conflict/status"); } catch (_e) { /* keep the last read; the server checks anyway */ }
    return _lastStatus || {};
  }

  //: Why a job did not start: a restore being applied holds every start (row 383), else the one conflict job is running.
  function _busy(r) {
    return r && r.restore ? _t("A restore is being applied; try again when it finishes.")
      : _t("A conflict load is already running; try again when it finishes.");
  }

  function _heldLines(ds, d) {
    if (!d || !d.held) return [_tf("{name}: not loaded yet.", {name: _name(ds)})];
    const heldOut = [_tf("{name} version {version}: {events} events, {first} to {last}, in {countries} countries of today.",
      {name: _name(ds), version: d.version, events: d.events, first: d.first_date ? ooIsoDate(d.first_date) : "?",
       last: d.last_date ? ooIsoDate(d.last_date) : "?", countries: d.countries})];
    heldOut.push(_tf("{nocoord} have no map point; {nocountry} have no country of today ({former} in a state that no longer exists).",
      {nocoord: d.no_coordinates, nocountry: d.no_country, former: d.former_state}));
    const cfTally = d.tally || {};
    const unread = (cfTally.skipped_no_id || 0) + (cfTally.skipped_duplicate_id || 0) + (cfTally.ragged_rows || 0);
    if (unread) heldOut.push(_tf("{n} rows of the file were left out: no readable id, an id already read, or cells that do not line up with the header (counted, never guessed).", {n: unread}));
    heldOut.push(d.origin === "fetch"
      ? _tf("Fetched from ucdp.uu.se on {date}.", {date: d.loaded_at ? ooIsoDate(d.loaded_at) : "?"})
      : _tf("Imported from a file on {date}.", {date: d.loaded_at ? ooIsoDate(d.loaded_at) : "?"}));
    if (d.replaced_version) {
      heldOut.push(_tf("It replaced version {version} ({n} events).", {version: d.replaced_version, n: d.replaced_events || 0}));
    }
    return heldOut;
  }

  async function loadConflict() {
    const cfCounts = document.getElementById("conflict-counts");
    if (!cfCounts) return;
    if (!_wired) {
      _wired = true;
      for (const ds of ["ged", "candidate"]) {
        const b = document.getElementById("conflict-fetch-" + ds);
        if (b) b.addEventListener("click", () => conflictFetch(ds));
      }
      const ib = document.getElementById("conflict-import-btn");
      if (ib) ib.addEventListener("click", conflictImport);
    }
    try {
      _lastStatus = await api("/api/conflict/status");
      conflictRepaint();
    } catch (e) {
      const err = e.message;
      ooLive(cfCounts, () => _t("Conflict events status failed:") + " " + ooSaidText({reason: err}, "reason"));
    }
  }

  // Draws the held-release lines from the last status read, in the active language. Called after each read and from
  // app-boot's ONE oo:langchange listener, so a language switch redraws them without a request. Text nodes only.
  let _lastStatus = null;
  function conflictRepaint() {
    const cfHost = document.getElementById("conflict-counts");
    if (!cfHost || !_lastStatus) return;
    cfHost.setAttribute("data-i18n-dyn", "");
    const held = _lastStatus.datasets || {};
    cfHost.replaceChildren(...["ged", "candidate"].map((ds) => {
      const block = document.createElement("div");
      block.style.marginTop = "4px";
      for (const line of _heldLines(ds, held[ds])) {
        const row = document.createElement("div");
        row.textContent = line;
        block.appendChild(row);
      }
      const d = held[ds];
      if (d && d.held) {
        // Row 1152 (R1098): removal is the person's own explicit act, one release at a time, confirmed by name and count.
        const rm = document.createElement("button");
        rm.type = "button";
        rm.style.marginTop = "4px";
        rm.textContent = _tf("Remove {name} version {version}", {name: _name(ds), version: d.version});
        rm.addEventListener("click", () => conflictRemove(ds, d.version, d.events));
        block.appendChild(rm);
      }
      if (d && !d.held && d.unheld_rows > 0) {
        // Rows a stopped or failed removal left: no view shows them; the person may clear them here (row 1152).
        const note = document.createElement("div");
        note.textContent = _tf("{name}: {n} rows that belong to no held release are still stored; no view shows them.", {name: _name(ds), n: d.unheld_rows});
        block.appendChild(note);
        const clr = document.createElement("button");
        clr.type = "button";
        clr.style.marginTop = "4px";
        clr.textContent = _tf("Clear {n} leftover rows", {n: d.unheld_rows});
        clr.addEventListener("click", () => conflictClear(ds, d.unheld_rows));
        block.appendChild(clr);
      }
      return block;
    }));
    const rel = _lastStatus.releases || {};
    for (const ds of ["ged", "candidate"]) {
      const b = document.getElementById("conflict-fetch-" + ds);
      if (b && rel[ds]) {
        const v = rel[ds].version;
        ooLive(b, () => ds === "ged" ? _tf("Fetch GED {version}", {version: v}) : _tf("Fetch Candidate {version} (preliminary)", {version: v}));
      }
    }
    const last = _lastStatus.last || {};
    const cfSt = document.getElementById("conflict-status");
    // A past outcome is shown as one: its dataset and time beside it, never as the state of now.
    if (cfSt && last.ok === false && !cfSt.textContent) {
      const lastArgs = {name: last.dataset ? _name(last.dataset) : "?", date: last.at ? ooIsoDate(last.at) : "?"};
      ooLive(cfSt, () => last.origin === "remove"
        ? _tf("Last removal ({name}, {date}): {why}", {...lastArgs, why: _whyFor(last)})
        : _tf("Last load ({name}, {date}): {why}", {...lastArgs, why: _whyFor(last)}));
    }
  }

  async function _follow(followEl) {
    const job = await pollJobStatus("/api/conflict/load/status");
    if (_jobStillRunning(job)) {
      ooLive(followEl, () => _t("Still running in the background — check the task manager for the result."));
      return;
    }
    const r = job.result || {};
    // A load that returned a result finished, even when Stop was pressed after its release went live (the old rows' cleanup):
    // what it returned is what happened, so it is never reported as a failure.
    if (!r.state && (job.state === "error" || job.state === "cancelled")) {
      let last = {reason: "other"};
      try { last = (await api("/api/conflict/status")).last || last; } catch (_e) { /* keep "other" */ }
      const reason = last.reason || "other";
      // What the server found (a content type, a version, the missing columns) follows, labelled as its own English words.
      const found = typeof job.error === "string" && reason !== "stopped" && reason !== "kill_switch" ? job.error : "";
      ooLive(followEl, () => _whyFor(last) + (found ? " " + ooSaidText({reason: found}, "reason") : ""));
      loadConflict();
      return;
    }
    const leftNote = () => (r.sweep_failed ? " " + _t("Clearing its rows stopped on an error.") : "")
      + (r.state_unread ? " " + _t("What is held now could not be read back; look again.") : "")
      + (r.rows_left_unread ? " " + _t("How many of its rows are left could not be counted; look again.") : "")
      + (r.rows_left ? " " + _tf("{n} of its rows were not cleared yet; no view shows them. Clear them below, or the next load of this dataset clears them.", {n: r.rows_left}) : "");
    if (r.state === "removed") {
      ooLive(followEl, () => _tf("Removed {name} version {version}: {n} events.", {name: _name(r.dataset), version: r.version, n: r.events || 0})
        + leftNote());
    } else if (r.state === "held_again") {
      ooLive(followEl, () => _tf("{name}: a restore made version {version} the held release while the removal ran, so a release is held again.",
        {name: _name(r.dataset), version: r.held_version}));
    } else if (r.state === "held_changed") {
      ooLive(followEl, () => _tf("{name} changed since you confirmed (another load or a restore). Nothing was replaced; look again and confirm again.",
        {name: _name(r.dataset)}));
    } else if (r.state === "cleared") {
      ooLive(followEl, () => _tf("Cleared {n} leftover rows of {name}.", {n: r.rows_removed || 0, name: _name(r.dataset)})
        + leftNote());
    } else if (r.state === "moved") {
      ooLive(followEl, () => _tf("{name} changed since this page was drawn (another load or a restore). Nothing was removed; look again.",
        {name: _name(r.dataset)}));
    } else if (r.state === "already_held") {
      ooLive(followEl, () => _tf("{name} version {version} is already the one held. Nothing changed.",
        {name: _name(r.dataset), version: r.version}));
    } else if (r.state === "older_than_held") {
      ooLive(followEl, () => _tf("{name} version {version} is older than version {held}, which is held. Nothing changed.",
        {name: _name(r.dataset), version: r.version, held: r.held_version}));
    } else {
      ooLive(followEl, () => _tf("Loaded {name} version {version}: {n} events.", {name: _name(r.dataset), version: r.version, n: r.events || 0}));
    }
    loadConflict();
  }

  async function conflictFetch(ds) {
    const cfStatus = document.getElementById("conflict-status");
    // The ONE consent (invariant #14), naming the host and what leaves; already online, the same words are asked again.
    const ask = ds === "ged"
      ? _t("Download UCDP's GED release (about 39 MB) from ucdp.uu.se. Nothing from your library is sent; UCDP sees this computer's internet address and the time of the request")
      : _t("Download UCDP's preliminary Candidate release (about 2 MB) from ucdp.uu.se. Nothing from your library is sent; UCDP sees this computer's internet address and the time of the request");
    // R1098: a fetch replaces an older held release only as the person's own step, and its consent says so with the count.
    const fresh = await _freshStatus();
    const heldNow = (fresh.datasets || {})[ds];
    const wanted = ((fresh.releases || {})[ds] || {}).version;
    const replaces = heldNow && heldNow.held && wanted && _newer(wanted, heldNow.version)
      ? " " + _tf("This replaces the {name} release held now, version {version} ({n} events).",
        {name: _name(ds), version: heldNow.version, n: heldNow.events || 0})
      : "";
    const fullAsk = ask + replaces;
    if (typeof ensureOnline !== "function" || !await ensureOnline(fullAsk, {confirmIfOnline: fullAsk})) return;
    if (cfStatus) ooLive(cfStatus, () => _t("Downloading from ucdp.uu.se in the background…"));
    try {
      const started = await api("/api/conflict/fetch", {method: "POST", body: JSON.stringify({dataset: ds, consent: true, held: _heldRef(heldNow)})});
      if (started && started.started === false) {
        ooLive(cfStatus, () => _busy(started));
        return;
      }
      await _follow(cfStatus);
    } catch (e) {
      // A 409 is the server's own airplane-mode refusal (switched on between the consent and the request): named as such.
      if (e.status === 409) { ooLive(cfStatus, () => _why("kill_switch")); return; }
      const err = e.message;
      ooLive(cfStatus, () => _t("Conflict fetch failed:") + " " + ooSaidText({reason: err}, "reason"));
    }
  }

  async function conflictImport() {
    const cfImpStatus = document.getElementById("conflict-status");
    const cfInput = document.getElementById("conflict-file");
    const f = cfInput && cfInput.files && cfInput.files[0];
    if (!f) { ooLive(cfImpStatus, () => _t("Choose a UCDP file first.")); return; }
    // Larger than any release can be here: refused before sending, so the browser never reports a cut connection instead.
    const most = (_lastStatus || {}).max_file_bytes;
    if (most && f.size > most) { ooLive(cfImpStatus, () => _why("too_large")); return; }
    // R1098: an import replaces an older held release only as the person's own step; the confirm names what is held.
    const heldAll = (await _freshStatus()).datasets || {};
    const heldList = ["ged", "candidate"].filter((k) => heldAll[k] && heldAll[k].held)
      .map((k) => _tf("{name} version {version} ({n} events)", {name: _name(k), version: heldAll[k].version, n: heldAll[k].events || 0}));
    if (heldList.length && !window.confirm(_tf("If the file holds a newer release of a dataset held here, that held release and its events are replaced: {list}. Continue?",
      {list: heldList.join("; ")}))) return;
    ooLive(cfImpStatus, () => _t("Reading the file…"));
    try {
      const res = await fetch("/api/conflict/import?name=" + encodeURIComponent(f.name)
        + "&ged=" + encodeURIComponent(_heldRef(heldAll.ged)) + "&candidate=" + encodeURIComponent(_heldRef(heldAll.candidate)),
        {method: "POST", body: f, headers: {"Content-Type": "application/octet-stream"}});
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        // What was found is the server's own words (row 1149 condition 2): shown, labelled as English, after the keyed line.
        const found = typeof d.detail === "string" ? d.detail : "";
        const said = found ? " " + ooSaidText({reason: found}, "reason") : "";
        if (res.status === 413) ooLive(cfImpStatus, () => _why("too_large") + said);
        else if (res.status === 422 && found.startsWith("held ")) ooLive(cfImpStatus, () => _t("Conflict import failed:") + said);
        else if (res.status === 422 || res.status === 415) ooLive(cfImpStatus, () => _why("not_a_release") + said);
        else ooLive(cfImpStatus, () => _t("Conflict import failed:") + " " + ooSaidText({reason: found || ("HTTP " + res.status)}, "reason"));
        return;
      }
      if (d.started === false) {
        ooLive(cfImpStatus, () => _busy(d));
        return;
      }
      ooLive(cfImpStatus, () => _tf("Loading {name} version {version}…", {name: _name(d.dataset), version: d.version}));
      await _follow(cfImpStatus);
    } catch (e) {
      const err = e.message;
      ooLive(cfImpStatus, () => _t("Conflict import failed:") + " " + ooSaidText({reason: err}, "reason"));
    }
  }

  async function conflictRemove(ds, version, events) {
    const cfRmStatus = document.getElementById("conflict-status");
    if (!window.confirm(_tf("Remove {name} version {version} and its {n} events from this library? Nothing else is removed and nothing is sent. A backup made before keeps it; loading or restoring the release again brings it back.",
      {name: _name(ds), version: version, n: events || 0}))) return;
    ooLive(cfRmStatus, () => _tf("Removing {name} version {version}…", {name: _name(ds), version: version}));
    try {
      const started = await api("/api/conflict/remove", {method: "POST",
        body: JSON.stringify({dataset: ds, version: version, events: events || 0, confirm: true})});
      if (started && started.started === false) {
        ooLive(cfRmStatus, () => _busy(started));
        return;
      }
      await _follow(cfRmStatus);
    } catch (e) {
      const err = e.message;
      ooLive(cfRmStatus, () => _t("Conflict removal failed:") + " " + ooSaidText({reason: err}, "reason"));
    }
  }

  async function conflictClear(ds, n) {
    const cfClStatus = document.getElementById("conflict-status");
    if (!window.confirm(_tf("Clear the {n} leftover rows of {name} from this library? They belong to no held release and no view shows them. Nothing is sent.",
      {n: n, name: _name(ds)}))) return;
    try {
      const started = await api("/api/conflict/remove", {method: "POST", body: JSON.stringify({dataset: ds, confirm: true})});
      if (started && started.started === false) {
        ooLive(cfClStatus, () => _busy(started));
        return;
      }
      await _follow(cfClStatus);
    } catch (e) {
      const err = e.message;
      ooLive(cfClStatus, () => _t("Conflict removal failed:") + " " + ooSaidText({reason: err}, "reason"));
    }
  }

  window.conflictClear = conflictClear;
  window.conflictRemove = conflictRemove;
  window.loadConflict = loadConflict;
  window.conflictRepaint = conflictRepaint;
  window.conflictFetch = conflictFetch;
  window.conflictImport = conflictImport;
})();
