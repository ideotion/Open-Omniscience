/* app-living.js — the Living sources view (Q1016; gate row O, S04-08's S6)

   One view for the sources that keep changing after they are collected: Wikipedia,
   law and maps. Each has its coverage, its freshness, its storage, and a timeline of
   changes whose stored diff opens in place. It replaces the tracked-changes dialog
   (#wiki-tc): that view's own renderer (loadWikiTC / _wikiRevRow, app-map.js) now
   draws into this tab, so a watched page's history is read beside the others rather
   than over them.

   COUNTS AND DATES, NEVER A VERDICT. Freshness is the newest and the oldest check,
   never "stale": how recent is recent enough depends on the story, and no threshold
   was ruled. A change the stream only COUNTED reads as counted, never as a change
   with nothing in it. Every figure carries its method in the hover (#oo-tip).

   The renderers below are pure (payload, t, tf) -> HTML so they can be driven in
   node (tests/living_sources_node_test.js) and reused as a Home family if the
   placement moves there; only the load* functions touch the DOM or the network,
   and the network is loopback.
*/
    let _livingSubtabs = null;
    let _livingView = "wiki";
    let _livingOverview = null;
    let _livingStreamOffset = 0;
    const _LIVING_KINDS = ["wiki", "law", "osm"];
    const _LIVING_STREAM_PAGE = 50;

    // A stored UTC instant, said as UTC. Every timestamp this view shows is UTC on the
    // wire; printing its digits without the zone would read as the operator's own time.
    function livingWhen(iso, t) {
      if (!iso) return t("never");
      return _ltrIsolate(String(iso).slice(0, 16).replace("T", " ")) + " UTC";
    }

    function livingSigned(n) {
      if (typeof n !== "number") return "";
      return _ltrIsolate((n > 0 ? "+" : "") + n);
    }

    // One figure: a label, a value and the method behind it. `html` marks a value that
    // is already markup (the storage cells reused from Settings -> Storage).
    function livingFactHtml(f) {
      const val = f.html ? f.value : esc(f.value);
      return `<div class="living-fact"${f.hover ? ` title="${esc(f.hover)}"` : ""}>`
        + `<div class="muted">${esc(f.label)}</div><div class="living-fact-v">${val}</div></div>`;
    }

    function livingGroupsHtml(groups) {
      return groups.map((g) =>
        `<h3 class="lib-sub">${esc(g.title)}</h3>`
        + `<div class="living-facts">${g.facts.map(livingFactHtml).join("")}</div>`).join("");
    }

    function _livingUnmeasured(block, t) {
      const why = block && block.reason === "lane-never-run"
        ? t("Not run yet") : t("Could not be read");
      const hover = block && block.reason === "lane-never-run"
        ? t("This lane has no database file yet: it has never run.")
        : t("This part could not be read just now. The other figures on this page are unaffected.");
      return [{ label: t("State"), value: why, hover }];
    }

    // The same two cells Settings -> Storage draws, so the two surfaces cannot come to
    // disagree -- minus the budget's edit box: this tab shows data, and the setting
    // stays in Settings (invariant #8).
    function livingStorageGroup(storage, t) {
      const facts = [];
      if (!storage) {
        facts.push({ label: t("On disk"), value: t("Could not be read"),
          hover: t("The storage report could not be read just now.") });
      } else {
        facts.push({ label: t("On disk"), value: _storageSizeHtml(storage), html: true });
        const budget = Object.assign({}, storage.budget || {}, { setting: null });
        facts.push({ label: t("Budget"), value: _storageBudgetHtml(Object.assign({}, storage, { budget })) || "—",
          html: true, hover: t("Budgets are set in Settings → Data & backup.") });
      }
      return { title: t("Storage"), facts };
    }

    // The allpages walk (Q701 = c; S05-06): what it is doing, and each edition's pages seen
    // of the edition's OWN article count. "N of M", never a bar or a percentage: the edition
    // counts a slightly different set than the walk lists (redirects, pages without links),
    // so the ratio can pass 100% and a bar would draw that as a finished job that is not.
    const _LIVING_WALK_STATE = {
      off: "Off", walking: "Walking", paused: "Paused", waiting: "Waiting",
      complete: "Complete", not_started: "Not started yet", not_running: "Not running now",
    };
    const _LIVING_WALK_WHY = {
      network_off: "Airplane mode is on.",
      transport_unavailable: "Protected mode has no usable proxy, and the walk never goes direct.",
      storage_budget_spent: "The lane's storage budget is spent.",
      connection_failed: "The connection or the proxy did not answer.",
      service_busy: "The wiki asked clients to slow down.",
      request_refused: "The wiki refused the request.",
      malformed_response: "The answer could not be read.",
    };
    const _LIVING_TRANSPORT = {
      direct: "direct connection", proxy: "your proxy", pool: "your proxy pool",
    };

    function _livingCount(n) {
      return typeof fmtNum === "function" ? fmtNum(Number(n) || 0, 0) : String(Number(n) || 0);
    }

    function livingWalkGroup(src, t, tf) {
      const w = src.walk || {};
      const stateKey = w.enabled === false ? "off" : (w.state || "not_running");
      const word = _LIVING_WALK_STATE[stateKey] ? t(_LIVING_WALK_STATE[stateKey]) : String(stateKey);
      // The reader's own separator (ooLabelText): a welded ": " reads wrong in a locale
      // whose colon is full-width (2026-09-27 re-walk O-5).
      // Row 254 (R766): settings that could not be read are not a protected mode anyone chose.
      const why = (w.reason === "transport_unavailable" && w.stored === "unreadable")
        ? "The settings could not be read, so the walk is refused as if protected mode were on, and never goes direct."
        : _LIVING_WALK_WHY[w.reason];
      const value = w.reason && why ? ooLabelText(word, t(why)) : word;
      // "State", never the group's own title again (the repeated-title defect the
      // 2026-09-25 Chromium walk found on "Pages you track").
      const facts = [{
        label: t("State"), value,
        hover: w.enabled === false
          ? t("The walk lists every article title in the editions you follow, 50 per request, one request at a time. It is off: switch it on in Settings → Wikipedia.")
          : t("The walk lists every article title in the editions you follow, 50 per request, one request at a time, and stores titles, sizes and Wikidata ids, never text. It runs only while the live stream runs."),
      }];
      if (w.measured !== true) return { title: t("Page walk"), facts };
      facts.push(
        { label: t("Pages seen"), value: _livingCount(w.pages_seen),
          hover: t("Distinct article pages the walk has listed in its current pass, across every edition.") },
        { label: t("Requests answered"), value: _livingCount(w.requests),
          hover: t("Answers the walk read in full, across every edition. A refused request is not counted here: it is recorded on its edition, with its reason.") },
        { label: t("Answers weighed"), value: humanBytes(w.response_bytes || 0),
          hover: t("The size of the JSON the wiki sent back, as it was read.") },
      );
      for (const e of (w.editions || [])) {
        // Q302 / Q306: the 639-2/T code is what shows, the name in the UI language is the
        // hover -- the same rule the stream's own rows follow through ooLangCell.
        const code = (typeof ooLangCode === "function" ? ooLangCode(e.edition) : "") || String(e.edition);
        const name = typeof ooLangName === "function" ? ooLangName(e.edition, "") : "";
        let value = typeof e.edition_articles === "number"
          ? tf("{n} of {m}", { n: _livingCount(e.pages_seen), m: _livingCount(e.edition_articles) })
          : tf("{n} of an unknown total", { n: _livingCount(e.pages_seen) });
        if (e.completed_at) value += " · " + t("pass complete");
        else if (e.consecutive_failures > 0) value += " · " + t("waiting");
        const refusal = e.consecutive_failures > 0 && _LIVING_WALK_WHY[e.last_error]
          ? " " + t(_LIVING_WALK_WHY[e.last_error]) + " " + t("It is asked again after a pause that doubles each time, up to an hour.")
          : "";
        const explain = t("Pages the walk listed in this edition, of the edition's own article count. The edition counts its articles its own way, so the first number can pass the second.");
        facts.push({ label: code, value,
          hover: (name && name !== code ? ooLabelText(name, explain) : explain) + refusal });
      }
      const rates = (w.throughput && w.throughput.by_transport) || {};
      for (const k of Object.keys(rates)) {
        const r = rates[k] || {};
        if (!r.hours) continue;
        const via = _LIVING_TRANSPORT[k] ? t(_LIVING_TRANSPORT[k]) : String(k);
        facts.push({ label: tf("Measured rate, {transport}", { transport: via }),
          value: tf("{n} pages an hour", { n: _livingCount(Math.round(r.pages / r.hours)) }),
          hover: t("Pages listed per hour, over the hours in the last 7 days with at least one walk request on this transport. An hour the walk ran for only part of counts whole, so this reads low, never high.") });
      }
      return { title: t("Page walk"), facts };
    }

    // Per-edition coverage (v0.6 row D, S06-03 S1 + S3): pages seen of the edition's OWN article count, the full-text range, the last
    // event and the gaps by reason. Counts as "N of M", never a bar or a score; the located-share row says why it is empty.
    function livingCoverageGroup(src, t, tf) {
      const c = src.coverage || {};
      if (c.measured !== true) return { title: t("Edition coverage"), facts: _livingUnmeasured(c, t) };
      const facts = [];
      const eds = c.editions || [];
      // The ratio sums only the editions that have BOTH figures: a numerator from an edition with no total would pass a denominator that
      // leaves it out. An edition the walk never touched (pages_seen null) adds nothing and is said so on its own row, never as 0.
      const both = eds.filter((e) => e.has_run && typeof e.pages_seen === "number" && typeof e.edition_articles === "number");
      const seenAll = eds.reduce((n, e) => n + (e.has_run && typeof e.pages_seen === "number" ? e.pages_seen : 0), 0);
      const noTotal = eds.filter((e) => e.has_run && typeof e.edition_articles !== "number").length;
      // R774: the switch as stored, from the walk group's own read (never guessed when it could not be read).
      const walkOff = (src.walk || {}).enabled === false;
      facts.push({ label: t("All editions"),
        value: both.length
          ? tf("{n} of {m} pages seen", { n: _livingCount(both.reduce((n, e) => n + e.pages_seen, 0)),
              m: _livingCount(both.reduce((n, e) => n + e.edition_articles, 0)) })
          : (eds.some((e) => e.has_run && typeof e.pages_seen === "number")
            ? tf("{n} pages seen, total unknown", { n: _livingCount(seenAll) }) : t("Not measured yet")),
        hover: noTotal > 0
          ? tf("{n} editions have no article count yet; their pages are left out of both figures.", { n: _livingCount(noTotal) })
          : t("Pages the walk listed, of the editions' own article counts.") });
      for (const e of eds) {
        const code = (typeof ooLangCode === "function" ? ooLangCode(e.edition) : "") || String(e.edition);
        const name = typeof ooLangName === "function" ? ooLangName(e.edition, "") : "";
        let value;
        let hover = t("The edition counts its articles its own way, so pages seen can pass its total. A page promoted from the second tier to the first may be counted twice, so the full-text figure is a range.");
        if (!e.has_run) {
          value = t("No run yet");
          if (walkOff) value += " · " + t("total not read: the page walk is off");
        } else {
          if (typeof e.pages_seen !== "number") value = t("The walk has not run for this edition.");
          else if (typeof e.edition_articles === "number") {
            value = tf("{n} of {m} pages seen", { n: _livingCount(e.pages_seen), m: _livingCount(e.edition_articles) });
          } else value = tf("{n} pages seen, total unknown", { n: _livingCount(e.pages_seen) });
          const why = livingTotalWhy(e.edition_articles_read, t, tf);
          if (why) value += " · " + why;
          const ft = e.full_text || {};
          if (typeof ft.hot_pages_with_text === "number") {
            if (typeof ft.warm_pages_with_text === "number") {
              const lo = Math.max(ft.hot_pages_with_text, ft.warm_pages_with_text);
              const hi = ft.hot_pages_with_text + ft.warm_pages_with_text;
              hover += " " + tf("Full text held for between {lo} and {hi} pages.", { lo: _livingCount(lo), hi: _livingCount(hi) });
            } else if (ft.hot_pages_with_text > 0) {
              hover += " " + tf("Full text held for at least {n} pages; the second tier has not run.", { n: _livingCount(ft.hot_pages_with_text) });
            }
          }
          hover += " " + tf("Last event: {when}.", { when: e.last_event_unreadable ? t("Could not be read") : livingWhen(e.last_event_recorded_at, t) });
          const g = e.gaps || {};
          if (g.total > 0) hover += " " + tf("{n} stretches the lane did not see.", { n: _livingCount(g.total) });
        }
        facts.push({ label: code, value, hover: (name && name !== code ? ooLabelText(name, hover) : hover) });
      }
      if (walkOff) facts.push(livingWalkSwitchFact(t));
      facts.push(livingLocatedFact(c.located, t, tf));
      return { title: t("Edition coverage"), facts };
    }

    // Row 257 / R774: why an edition's article total is absent, or that one read earlier is no longer refreshed -- never an empty or
    // zero total that could read as a measurement. "" when the total was read and is kept fresh (the figure speaks for itself).
    // Airplane and protected mode are named as such (the pause's own words, #14e); a count read the edition refused is named with its
    // time, apart from any later batch refusal.
    function livingTotalWhy(r, t, tf) {
      const s = (r && r.state) || "";
      if (s === "not_read_walk_off") return t("total not read: the page walk is off");
      if (s === "stale_walk_off") {
        return tf("total read {when}, no longer refreshed: the page walk is off", { when: livingWhen(r.at, t) });
      }
      if (s === "not_read_paused" || s === "not_read_refused") {
        const reason = _LIVING_WALK_WHY[r.reason] ? t(_LIVING_WALK_WHY[r.reason]) : String(r.reason || "?");
        return s === "not_read_refused"
          ? tf("total not read ({when}): {reason}", { when: livingWhen(r.at, t), reason })
          : tf("total not read: {reason}", { reason });
      }
      if (s === "answer_unreadable") return t("total not read: the edition's answer held no article count");
      if (s === "not_read_not_running") return t("total not read: the walk runs only while the live stream runs");
      if (s === "unknown") return t("total not read: the walk's switch could not be read");
      return "";
    }

    // R774: the walk switch one click away from the coverage it explains. The same save as Settings -> Wikipedia (saveWikiWalk), and
    // the same visible cost text beside it: turning the walk on starts the egress Settings describes, never a second, unseen one.
    function livingWalkSwitchFact(t) {
      const btn = `<button type="button" class="tiny secondary" data-on-click="livingWalkOn(this)">${esc(t("Turn the page walk on"))}</button>`;
      return { label: t("Page walk"), html: true,
        value: btn + ` <span class="muted">${esc(t("Slow and long: 50 titles a request, one request at a time, for several days, and one request per edition for its article count, asked again only after a refusal. It keeps titles, sizes and Wikidata ids, never text, inside the lane's storage budget, and runs only while the stream runs."))}</span>`,
        hover: t("The article totals come only from the page walk, so none is read while it is off. It reads each one from that edition's own Wikipedia address, the host the walk itself uses, once per edition, and again only after a refusal.") };
    }

    async function livingWalkOn(btn) {
      if (btn) btn.disabled = true;
      try {
        if (typeof saveWikiWalk === "function") await saveWikiWalk(true);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // R17 step 4 (S06-03 S2 + S3, R678): addresses from place infoboxes, located only in the local OpenStreetMap index. Counts, never a
    // share or a bar; the scan is incremental, so the hover says how many stored pages it has read. An absent block says so, never 0.
    function livingLocatedFact(loc, t, tf) {
      const label = t("Addresses located");
      if (!loc || loc.measured !== true) return { label, value: t("Not measured yet"), hover: t("Addresses outside your OpenStreetMap countries are not located.") };
      const sum = (k) => Object.values(loc.per_edition || {}).reduce((n, row) => n + (typeof row[k] === "number" ? row[k] : 0), 0);
      const found = sum("found");
      const value = found
        ? tf("{n} of {m} addresses located", { n: _livingCount(sum("located")), m: _livingCount(found) })
        : t("No address found yet");
      const parts = [];
      if (found) {
        parts.push(tf("{a} ambiguous, {b} not located, {c} outside your OpenStreetMap countries, {d} without a house number.", {
          a: _livingCount(sum("ambiguous")), b: _livingCount(sum("not_located")),
          c: _livingCount(sum("outside_your_osm_countries")), d: _livingCount(sum("no_house_number")) }));
      }
      if (sum("no_osm_country") > 0) parts.push(t("No OpenStreetMap country is ingested, so no address can be located."));
      const person = sum("skipped_about_a_person") + sum("skipped_a_home");
      if (person > 0) parts.push(tf("{n} pages about a person or a home were not read.", { n: _livingCount(person) }));
      if (sum("pending") > 0) parts.push(tf("{n} addresses are still being looked up.", { n: _livingCount(sum("pending")) }));
      const failed = sum("lookup_failed") + sum("osm_unreadable");
      if (failed > 0) parts.push(tf("{n} addresses could not be looked up: the OpenStreetMap index could not be read.", { n: _livingCount(failed) }));
      const read = loc.texts_read || {}, held = loc.texts_held || {};
      if (loc.complete !== true && ((read.hot || 0) + (read.warm || 0)) < ((held.hot || 0) + (held.warm || 0))) {
        parts.push(tf("Read {n} of {m} stored pages so far.", {
          n: _livingCount((read.hot || 0) + (read.warm || 0)), m: _livingCount((held.hot || 0) + (held.warm || 0)) }));
      }
      parts.push(t("Addresses outside your OpenStreetMap countries are not located."));
      return { label, value, hover: parts.join(" ") };
    }

    // Q707's WARM tier (S05-06's S1): the newest text of every OTHER page the stream reports
    // changed, latest + previous (Q710). Counts only. The share of the budget it leaves to
    // the followed pages is a proposed default, and the hover says so.
    const _LIVING_WARM_STATE = {
      off: "Off", fetching: "Fetching", paused: "Paused", waiting: "Waiting", caught_up: "Caught up",
      not_started: "Not started yet", not_running: "Not running now",
    };
    const _LIVING_WARM_WHY = {
      network_off: "Airplane mode is on.",
      transport_unavailable: "Protected mode has no usable proxy, and the lane never goes direct.",
      storage_budget_spent: "The lane's storage budget is spent.",
      warm_share_spent: "Changed pages have used their share of the storage budget; the rest is kept for the pages you follow.",
      connection_failed: "The connection or the proxy did not answer.",
      service_busy: "The wiki asked clients to slow down.",
      request_refused: "The wiki refused the request.",
      malformed_response: "The answer could not be read.",
    };

    function livingWarmGroup(src, t, tf) {
      const w = src.warm || {};
      const stateKey = w.enabled === false ? "off" : (w.state || "not_running");
      const word = _LIVING_WARM_STATE[stateKey] ? t(_LIVING_WARM_STATE[stateKey]) : String(stateKey);
      // Row 254 (R766): as for the walk above.
      const why = (w.reason === "transport_unavailable" && w.stored === "unreadable")
        ? "The settings could not be read, so the lane is refused as if protected mode were on, and never goes direct."
        : _LIVING_WARM_WHY[w.reason];
      const value = w.reason && why ? ooLabelText(word, t(why)) : word;
      const facts = [{
        label: t("State"), value,
        hover: w.enabled === false
          ? t("The lane can fetch the newest text of every other page the stream reports changed, 50 pages a request. That fetching is off: switch it on in Settings → Wikipedia.")
          : t("The lane fetches the newest text of every other page the stream reports changed, 50 pages a request, the longest-waiting first, and keeps each page's latest and previous text. It runs only while the live stream runs."),
      }];
      if (w.measured !== true) return { title: t("Other changed pages"), facts };
      facts.push(
        { label: t("Pages with text"), value: _livingCount(w.pages_with_text),
          hover: t("Pages holding a stored text: the latest this machine fetched and the one before it. A page deleted later keeps its text.") },
        { label: t("Waiting for text"), value: _livingCount(w.due),
          hover: t("Changed pages whose newest text has not been fetched yet, across every edition.") },
        { label: t("Texts fetched"), value: _livingCount(w.texts_fetched),
          hover: t("Every text stored. A page fetched three times counts three.") },
        { label: t("Now followed"), value: _livingCount(w.promoted),
          hover: t("Pages that became pages you follow after they changed. Every version of them is kept from then on, and the texts fetched before stay.") },
        { label: t("Requests answered"), value: _livingCount(w.requests),
          hover: t("Answers read in full, across every edition. A refused request is not counted here.") },
        { label: t("Answers weighed"), value: humanBytes(w.response_bytes || 0),
          hover: t("The size of the JSON the wiki sent back, as it was read.") },
      );
      if (typeof w.share === "number") {
        facts.push({ label: t("Stops at"), value: tf("{pct}% of the budget", { pct: Math.round(w.share * 100) }),
          hover: t("These texts stop when the lane file holds this share of its storage budget, and the rest is kept for the pages you follow. The share is a ruled default.") });
      }
      const waiting = w.waiting || {};
      for (const e of (w.editions || [])) {
        const code = (typeof ooLangCode === "function" ? ooLangCode(e.edition) : "") || String(e.edition);
        const name = typeof ooLangName === "function" ? ooLangName(e.edition, "") : "";
        let row = tf("{n} with text · {m} to fetch", { n: _livingCount(e.pages_with_text), m: _livingCount(e.due) });
        const token = waiting[e.edition];
        if (token) row += " · " + t("waiting");
        const refusal = token && _LIVING_WARM_WHY[token]
          ? " " + t(_LIVING_WARM_WHY[token]) + " " + t("It is asked again after a pause that doubles each time, up to an hour.")
          : "";
        const explain = t("Pages holding a text in this edition, and changed pages still waiting for theirs.");
        facts.push({ label: code, value: row,
          hover: (name && name !== code ? ooLabelText(name, explain) : explain) + refusal });
      }
      return { title: t("Other changed pages"), facts };
    }

    // How long the lane has run across restarts, and, when it has gone quiet, a visible line
    // saying so. Both come from the lane's own rows (``run`` in /api/living/overview), never
    // from this process's uptime, which a crash or an update resets. A lane that has shown no
    // sign of life is not a "run of 0 hours": it has no reading and the row is not drawn.
    function livingRunFacts(run, t, tf) {
      if (!run) return [];
      // A lane file that exists but shows no sign of life inside the window is NAMED, never
      // left blank: an absence hidden is the case where the row matters most (a lane that
      // stopped a week ago). An unreadable read is the same: it says so.
      if (run.measured !== true) {
        return [{ label: t("Run so far"),
          value: run.window_days
            ? tf("No sign of life in the last {n} days", { n: _livingCount(run.window_days) })
            : t("Could not be read"),
          // The "no sign of life" hover states a measured fact; an unreadable clock measured nothing.
          hover: run.window_days
            ? t("No change was recorded, no size sample taken and no walk request made in that time. This is not a run of zero hours; it is no reading.")
            : t("This part could not be read just now. The other figures on this page are unaffected.") }];
      }
      const facts = [
        { label: t("Run so far"),
          value: tf("{h} hours of activity, stops: {n}", { h: _livingCount(Math.round(run.hours)), n: _livingCount(run.stops_n) }),
          hover: t("Hours in which this install stored or requested something, counted across restarts. A stop is a hole of three or more silent hours; it says the lane showed no sign of life, not why.") },
      ];
      if (run.idle_now) {
        facts.push({ label: t("Stopped"),
          value: tf("No sign of life for {h} hours", { h: _livingCount(Math.round(run.idle_now.hours)) }),
          hover: t("After a restart the app starts offline and the lane waits. Go online with the airplane button to resume it: your place and your counts are kept.") });
        // The time is its own figure, so a narrow card never breaks a date across two lines.
        facts.push({ label: t("Last sign of life"), value: livingWhen(run.last_activity_at, t),
          hover: t("The newest hour in which this install stored or requested something for the lane.") });
      }
      return facts;
    }

    function livingWikiGroups(src, t, tf) {
      const s = src.stream || {};
      const stream = s.measured !== true ? _livingUnmeasured(s, t) : [
        { label: t("Pages followed"), value: String(s.pages),
          hover: t("Pages the live stream follows, in its own lane file.") },
        { label: t("Changes reported, last 30 days"), value: String(s.changes),
          hover: t("Changes the stream reported for the pages it follows, counted by when this machine recorded them.") },
        { label: t("Text stored for"), value: tf("{n} of {m}", { n: s.changes_with_text, m: s.changes }),
          hover: t("Under a budget the stream stores the text of some changes and counts the rest. A counted change has no diff.") },
        { label: t("Changes on pages you do not follow"), value: String(s.changes_not_followed),
          hover: t("Changes the stream reported for pages outside your list, counted but not stored.") },
        { label: t("Last change recorded"), value: livingWhen(s.last_change_at, t),
          hover: t("The newest change the stream recorded, on any page, followed or not.") },
        { label: t("Complete through"), value: s.contiguous_through ? livingWhen(s.contiguous_through, t) : t("Not declared yet"),
          hover: t("The earliest point every feed was read without a break. Changes before it are all here; after it, some may be missing.") },
        { label: t("Open gaps"), value: String(s.open_gaps),
          hover: t("Stretches of the feed the stream knows it missed and has not filled.") },
        ...livingRunFacts(s.run, t, tf),
      ];
      const k = src.tracked || {};
      const tracked = k.measured !== true ? _livingUnmeasured(k, t) : [
        { label: t("Pages"), value: String(k.pages),
          hover: t("The pages you added in Settings → Wikipedia.") },
        { label: t("Never checked"), value: String(k.never_checked) },
        { label: t("Newest check"), value: livingWhen(k.newest_check_at, t) },
        { label: t("Oldest check"), value: livingWhen(k.oldest_check_at, t),
          hover: t("The page checked longest ago. Freshness is shown as dates, never judged.") },
        { label: t("Revisions stored, last 30 days"), value: String(k.changes),
          hover: t("Counted by when this machine stored them, not by the edit's own date.") },
        { label: t("Flagged"), value: String(k.flagged),
          hover: t("Revisions a heuristic flagged, such as a large removal. A flag is a reason to look, not a finding.") },
      ];
      // Q707's order: the followed pages (the stream), the other changed pages, the tail.
      return [
        { title: t("Live stream"), facts: stream },
        livingWarmGroup(src, t, tf),
        livingWalkGroup(src, t, tf),
        livingCoverageGroup(src, t, tf),
        { title: t("Pages you track"), facts: tracked },
        livingStorageGroup(src.storage, t),
      ];
    }

    function livingLawGroups(src, t) {
      const k = src.tracker || {};
      const facts = k.measured !== true ? _livingUnmeasured(k, t) : [
        { label: t("Documents"), value: String(k.documents) },
        { label: t("Jurisdictions"), value: String(k.jurisdictions) },
        { label: t("Never checked"), value: String(k.never_checked) },
        { label: t("Newest check"), value: livingWhen(k.newest_check_at, t) },
        { label: t("Oldest check"), value: livingWhen(k.oldest_check_at, t),
          hover: t("The document checked longest ago. Freshness is shown as dates, never judged.") },
        { label: t("Changes, last 30 days"), value: String(k.changes),
          hover: t("Revisions whose text changed, counted by when this machine observed them. A re-check with no change is not counted.") },
        { label: t("Flagged"), value: String(k.flagged),
          hover: t("Changes a heuristic flagged. A flag is a reason to look, not a finding.") },
      ];
      return [{ title: t("Law tracker"), facts }, livingStorageGroup(src.storage, t)];
    }

    function livingMapGroups(src, t, tf) {
      const m = src.maps || {};
      let facts;
      if (m.measured !== true) {
        facts = _livingUnmeasured(m, t);
      } else {
        const st = m.by_state || {};
        facts = [
          { label: t("Regions"), value: String(m.regions) },
          { label: t("Downloaded"), value: String(st.done || 0) },
          { label: t("In progress"), value: String((st.downloading || 0) + (st.queued || 0)) },
          { label: t("Paused"), value: String(st.paused || 0) },
          { label: t("Failed"), value: String(st.error || 0) },
          { label: t("On disk"), value: humanBytes(m.bytes_on_disk || 0),
            hover: t("The bytes the map files hold on this machine, partial downloads included.") },
          ...livingMapDataDates(src.daily, t),
        ];
      }
      return [{ title: t("Map regions"), facts }, livingDailyGroup(src.daily, t, tf), livingStorageGroup(src.storage, t)];
    }

    // R790 (row 311): the date of the map data, from the cut countries' own dates (R775's one reading, sent by the daily block): the
    // newest and the oldest, a country whose daily files were applied without their date being read named apart and never in either.
    // With no cut country the row reads exactly as before: a downloaded file's date is read only when its country is cut.
    function livingMapDataDates(d, t) {
      if (!d || d.measured !== true || !(d.countries_cut > 0) || !("newest_data_at" in d)) {
        return [{ label: t("Date of the map data"), value: t("Not recorded"),
          hover: t("A map extract carries the date of its data in its own header, which the app does not read yet. The date the file was written here is a different fact, so it is not shown in its place.") }];
      }
      const rows = [
        { label: t("Newest map data"), value: d.newest_data_at ? livingWhen(d.newest_data_at, t) : t("Not recorded"),
          hover: t("The newest data date among the cut countries: the own date of the last daily change file applied, or the extract's own date where none was. Never the day a file was applied here.") },
        { label: t("Oldest map data"), value: d.oldest_data_at ? livingWhen(d.oldest_data_at, t) : t("Not recorded"),
          hover: t("The oldest data date among the cut countries, read the same way as the newest. Freshness is shown as dates, never judged.") },
      ];
      const unread = d.date_not_read || [];
      if (unread.length) {
        rows.push({ label: t("Data date not read"), html: true, value: unread.map((a) => ooCountryCell(a)).join(", "),
          hover: t("Countries whose daily change files were applied without their data date being read. They are left out of the newest and oldest dates, because neither would be their own.") });
      }
      if (d.data_undated > 0) {
        rows.push({ label: t("Extract states no date"), value: String(d.data_undated),
          hover: t("Cut countries whose extract carries no date of its own and that no daily change file has reached. They are left out of the newest and oldest dates.") });
      }
      rows.push({ label: t("Downloaded files not yet cut"), value: t("Not recorded"),
        hover: t("A downloaded file's data date is read when its country is cut. Until then it is not recorded, and the date the file was written here is a different fact, so it is not shown in its place.") });
      return rows;
    }

    // The OSM lane's daily change files (S06-01 S5): counts and the newest file's own date, then every re-baseline as a dated
    // event. A figure the lane could not give is "Not recorded" with the reason on hover, never 0 (a 0 reads as "reached nothing").
    function livingDailyGroup(d, t, tf) {
      const title = t("Daily change files");
      if (!d || d.measured !== true) return { title, facts: _livingUnmeasured(d || {}, t) };
      const why = t("This lane was cut by an older build and lacks the table this figure is read from. Cutting a country again creates it.");
      const num = (v) => (typeof v === "number"
        ? { value: String(v) } : { value: t("Not recorded"), hover: why });
      const events = d.rebaselines || [];
      const rows = events.map((e) => `<div>${esc(livingWhen(e.detected_at, t))} \u00b7 ${ooCountryCell(e.alpha3)}</div>`);
      if (d.rebaselines_not_shown > 0) rows.push(`<div class="muted">${esc(tf("{n} older events are not shown.", { n: String(d.rebaselines_not_shown) }))}</div>`);
      return { title, facts: [
        { label: t("Countries cut"), value: String(d.countries_cut) },
        { label: t("Reached by the daily files"), value: String(d.countries_updated) },
        { label: t("Change files applied"), ...num(d.files_applied) },
        { label: t("Newest change file"),
          value: d.newest_file_at || !(d.countries_updated > 0) ? livingWhen(d.newest_file_at, t) : t("Not recorded"),
          hover: t("The date inside the newest change file applied to any country, not the day it was applied here.") },
        { label: t("Re-baselines"), ...num(d.rebaselines_total),
          hover: t("The mirror no longer held the change files a country needed, so it was cut again from a fresh extract. Each one is listed below with its date.") },
        { label: t("Cut again by hand"), ...num(d.hand_recuts),
          hover: t("Countries you cut again yourself instead of updating them. Counted apart: it was your choice, not a gap in the mirror's files.") },
        typeof d.rebaselines_total !== "number"
          ? { label: t("Re-baseline events"), value: t("Not recorded"), hover: why }
          : { label: t("Re-baseline events"), html: true, value: rows.length ? rows.join("") : esc(t("None")),
              hover: t("Dated by when this machine found the gap, newest first.") },
      ] };
    }

    function livingGroupsFor(src, t, tf) {
      if (!src) return [];
      if (src.kind === "wiki") return livingWikiGroups(src, t, tf);
      if (src.kind === "law") return livingLawGroups(src, t);
      if (src.kind === "osm") return livingMapGroups(src, t, tf);
      return [];
    }

    // A stored diff, line by line: added and removed lines coloured, everything else
    // (the unified headers and context) muted. Never a live re-diff -- the text drawn is
    // what was stored when the change arrived.
    // `law`: a stored law diff, whose every line is a +added or -removed line of the law (or a
    // note): it has no unified-diff headers, so a law line that starts "++" or "--" is stored
    // as "+++ ..." or "--- ..." and must colour as the change it is, not as a header (row 1280).
    function livingDiffHtml(text, law) {
      return String(text || "").split("\n").map((l) => {
        // A counted law diff's own notes (row 1278) show translated (ooLawDiffNote, app-core.js).
        const note = (typeof ooLawDiffNote === "function") ? ooLawDiffNote(l) : null;
        if (note !== null) return `<div class="living-diff-l" style="color:var(--muted);font-style:italic">${esc(note)}</div>`;
        const head = !law && (l.startsWith("+++") || l.startsWith("---") || l.startsWith("@@"));
        const cls = head ? "muted" : l.charAt(0) === "+" ? "ok" : l.charAt(0) === "-" ? "err" : "muted";
        return `<div class="living-diff-l" style="color:var(--${cls})">${esc(l)}</div>`;
      }).join("");
    }

    // One opened stream diff, from the revision payload: the stored lines, the truncation
    // note when the server cut it, and what the diff is (and is not) measured against.
    function livingDiffBoxHtml(d, t, tf) {
      let html = `<div class="living-diff">${livingDiffHtml(d.diff_text)}</div>`;
      if (d.truncated) {
        html += `<div class="muted small">${esc(tf("Showing the first {n} characters of {m}.", { n: (d.diff_text || "").length, m: d.diff_chars }))}</div>`;
      }
      return html + `<div class="muted small">${esc(t("The diff stored when this change arrived, against the lane's previous stored text: not a live re-diff, and not necessarily the source's previous revision."))}</div>`;
    }

    // The four kinds the lane knows, each to the NOUN it is shown as ("delete" is keyed
    // elsewhere as a button's verb, which reads wrong on a label in several languages).
    const _LIVING_CHANGE_KINDS = { edit: "edit", create: "create", delete: "deletion", move: "move" };

    function livingStreamRowsHtml(changes, t, tf) {
      if (!changes || !changes.length) {
        return `<div class="muted">${esc(t("No changes recorded for the pages the stream follows yet."))}</div>`;
      }
      return changes.map((c) => {
        const kind = Object.prototype.hasOwnProperty.call(_LIVING_CHANGE_KINDS, c.change_kind)
          ? `<span class="pill">${esc(t(_LIVING_CHANGE_KINDS[c.change_kind]))}</span>`
          : `<span class="pill" title="${esc(t("The source's own word for this change, shown as it was sent."))}">${esc(c.change_kind || "?")}</span>`;
        let what;
        if (!c.text_stored) {
          what = `<span title="${esc(t("Under a budget the stream stores the text of some changes and counts the rest. A counted change has no diff."))}">${esc(t("Counted only: its text was not stored."))}</span>`;
        } else if (c.diff_method === "unified") {
          what = esc(tf("Lines added: {added}, removed: {removed}", { added: c.diff_added, removed: c.diff_removed }))
            + ` <button class="tiny secondary" data-diff-rev="${Number(c.revision_id)}" data-on-click="livingShowDiff(${Number(c.revision_id)}, this)">${esc(t("Show diff"))}</button>`;
        } else if (c.diff_method === "no-previous-text") {
          what = esc(t("Text stored; there was no earlier stored text to compare it with."));
        } else if (c.diff_method === "too-large") {
          what = esc(t("Text stored; too large to compare line by line."));
        } else {
          what = esc(t("Text stored."));
        }
        const delta = typeof c.byte_delta === "number"
          ? ` <span class="living-delta" title="${esc(t("Change in size, in bytes, as the source reported it."))}">${esc(livingSigned(c.byte_delta))}</span>` : "";
        return `<div class="living-row"><div class="living-row-head">`
          + `<span class="muted">${esc(livingWhen(c.recorded_at, t))}</span> · <b>${esc(c.title || c.external_id || "?")}</b>`
          // Q302: the language CODE (639-2/T) on screen, its name in the hover.
          + (c.language ? ` ${ooLangCell(c.language, { cls: "pill" })}` : "") + ` ${kind}${delta}</div>`
          + `<div class="muted small">${what}</div>`
          + (c.text_stored ? `<div id="living-diff-${Number(c.revision_id)}"></div>` : "")
          + `</div>`;
      }).join("");
    }

    function livingLawRowsHtml(changes, t) {
      if (!changes || !changes.length) {
        return `<div class="muted">${esc(t("No changes recorded for the documents the law tracker follows yet."))}</div>`;
      }
      return changes.map((c) => {
        // R1136: a reorder-only revision says so in words, never as a bare code or "no change".
        const reasons = (c.flag_reasons || []).filter(Boolean)
          .map((x) => `<span class="pill warn">${esc(x === "reordered" ? t("reordered; order not compared") : x === "moved" ? t("lines moved; none added or removed") : x)}</span>`).join(" ");
        const diff = c.kind === "return" ? lawReturnHtml(c)   // row 1531: the Law tab's own lines (app-gov-law.js)
          : (c.diff || "").trim()
          // The change's id travels on the fold, so a repaint (a language switch) can
          // re-open exactly the diffs the reader had open (2026-09-27 re-walk O-3).
          ? `<details data-change-id="${esc(String(c.id == null ? "" : c.id))}"><summary>${esc(t("Stored diff"))}</summary><div class="living-diff">${livingDiffHtml(c.diff, true)}</div></details>`
          : `<div class="muted small">${esc(t("No stored diff (no parent, or tracked without diffs)."))}</div>`;
        return `<div class="living-row"><div class="living-row-head">`
          + `<span class="muted">${esc(livingWhen(c.observed_at, t))}</span> · `
          // Q302: the alpha-3 code on screen, the country's name in the hover (as the Law tab).
          + `${ooCountryCell(c.jurisdiction, { cls: "pill" })} <b>${esc(c.title || "?")}</b>`
          + (typeof c.delta_bytes === "number" ? ` <span class="living-delta">${esc(livingSigned(c.delta_bytes))}</span>` : "")
          + (reasons ? ` ${reasons}` : "")
          // The local stored copy first (invariant #6); the official source is one more
          // click from there, through the reader's own confirmed link.
          + (c.document_id != null ? ` · <a href="/api/law/documents/${Number(c.document_id)}/view" target="_blank" rel="noopener"`
            + ` title="${esc(t("offline stored copy + history"))}">${esc(t("Read locally"))}</a>` : "")
          + `</div>${diff}</div>`;
      }).join("");
    }

    const _LIVING_MAP_STATE = {
      done: "Downloaded", downloading: "Downloading", queued: "Queued", paused: "Paused", error: "Failed",
    };

    function livingMapRowsHtml(downloads, t) {
      if (!downloads || !downloads.length) {
        return `<div class="muted">${esc(t("No map regions downloaded yet. Regions are downloaded from Settings → OpenStreetMap."))}</div>`;
      }
      const rows = downloads.map((d) => {
        const state = _LIVING_MAP_STATE[d.status] ? t(_LIVING_MAP_STATE[d.status]) : String(d.status || "?");
        const size = d.total_bytes
          ? `${humanBytes(d.downloaded_bytes || 0)} / ${humanBytes(d.total_bytes)}`
          : humanBytes(d.downloaded_bytes || 0);
        // The same cause line the task manager draws, from the same function, fed the
        // task manager's word for a failure (the manager itself writes "error").
        const why = typeof _jobWhy === "function"
          ? _jobWhy({ kind: "osm-map", state: d.status === "error" ? "failed" : d.status,
            paused_by: d.paused_by, held_by: d.held_by, error: d.error }, t) : "";
        return `<tr><td>${esc(t(d.name || d.key || "?"))}</td><td>${esc(state)}${why}</td><td>${esc(size)}</td></tr>`;
      }).join("");
      return `<table><thead><tr><th>${esc(t("Region"))}</th><th>${esc(t("State"))}</th>`
        + `<th>${esc(t("On disk"))}</th></tr></thead><tbody>${rows}</tbody></table>`;
    }

    // ---- wiring (DOM + loopback reads only) ----------------------------------------- //

    // The last payload each panel drew, so a language switch repaints the panel from
    // what it already holds -- no request, and nothing the reader opened is closed. The
    // switch used to re-run showLivingView, which re-fetched and rebuilt every list and
    // so collapsed an open stream diff and every open law diff (2026-09-27 re-walk O-3).
    let _livingStreamLast = null;   // {measured, reason, changes: [every row loaded], total}
    let _livingPagesLast = null;
    let _livingLawLast = null;
    let _livingMapsLast = null;
    const _livingDiffs = new Map();  // revision id -> the payload of a diff opened

    function _livingT() { return (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s); }
    function _livingTf() {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
    }
    // "Could not load: <reason>" with the reader's own separator (ooLabelText), never a
    // welded ": " -- the zh and ja colon is full-width, the fr one takes a space.
    function _livingFailHtml(msg, t) {
      return `<div class="muted">${esc(ooLabelText(t("Could not load"), msg))}</div>`;
    }

    async function loadLiving() {
      const nav = $("living-subtabs");
      // A re-open keeps the source the operator was reading; only the first open starts
      // on Wikipedia.
      if (nav && !_livingSubtabs) _livingSubtabs = ooSubtabs(nav, showLivingView, { initial: _livingView });
      else if (_livingSubtabs) _livingSubtabs.select(_livingView);
    }

    function showLivingView(kind) {
      if (_LIVING_KINDS.indexOf(kind) < 0) kind = "wiki";
      _livingView = kind;
      _LIVING_KINDS.forEach((v) => { const el = $("living-" + v); if (el) el.style.display = (v === kind) ? "" : "none"; });
      loadLivingOverview();
      if (kind === "wiki") { _livingStreamOffset = 0; loadLivingStream(); loadLivingPages(); loadWikiDivergence(($("wiki-div-q") || {}).value || ""); loadWikiAttention(); }
      else if (kind === "law") { loadLivingLaw(); loadLawEvolution(); }
      else if (kind === "osm") loadLivingMaps();
    }

    let _livingOverviewFailed = false;
    function renderLivingOverview() {
      const t = _livingT(), tf = _livingTf();
      const d = _livingOverview;
      if (!d) return;
      (d.sources || []).forEach((src) => {
        const el = $("living-" + src.kind + "-facts");
        if (el) el.innerHTML = livingGroupsHtml(livingGroupsFor(src, t, tf));
      });
      const st = $("living-status");
      // A failed re-read keeps its own held line: the read before it is never shown as current.
      if (st && !_livingOverviewFailed) {
        st.textContent = tf("Read {when}. Counts cover the last {days} days.", { when: livingWhen(d.read_at, t), days: d.window_days });
        st.title = t("Counts of what this machine recorded, read now. Nothing is sent anywhere.");
      }
    }

    // A switch Living sources shows was saved elsewhere (Settings → Wikipedia): a view already
    // drawn re-reads its overview, so it never keeps the state from before the change. A view
    // never opened is left alone -- it reads everything when it opens.
    function livingRefreshIfShown() {
      if (_livingOverview) loadLivingOverview();
    }

    async function loadLivingOverview() {
      const t = _livingT();
      try {
        _livingOverview = await api("/api/living/overview");
        _livingOverviewFailed = false;
        renderLivingOverview();
      } catch (e) {
        _livingOverviewFailed = true;
        const st = $("living-status");
        if (st) ooLive(st, () => ooLabelText(t("Could not load"), e.message));   // held (row 367)
      }
    }

    // The whole stream as loaded so far (every "Show older changes" page included).
    function renderLivingStream() {
      const t = _livingT(), tf = _livingTf();
      const box = $("living-stream"), btn = $("living-stream-more"), cap = $("living-stream-cap");
      const d = _livingStreamLast;
      if (!box || !d) return;
      if (d.measured !== true) {
        box.innerHTML = `<div class="muted">${esc(d.reason === "lane-never-run"
          ? t("The live stream has not run yet, so there is no timeline. Turn it on with the W button in the top bar.")
          : t("The live stream's file could not be read just now."))}</div>`;
        if (btn) btn.hidden = true;
        if (cap) cap.textContent = "";
        return;
      }
      box.innerHTML = livingStreamRowsHtml(d.changes, t, tf);
      _livingStreamCap();
    }
    function _livingStreamCap() {
      const tf = _livingTf();
      const btn = $("living-stream-more"), cap = $("living-stream-cap");
      const d = _livingStreamLast;
      if (!d || d.measured !== true) return;
      // A failed older page: the list loaded so far stays, its button stays to try again, and the cap says why.
      if (_livingStreamMoreErr != null) {
        const why = _livingStreamMoreErr;   // this failure's own reason, never whatever the variable holds later
        if (cap) ooLiveHtml(cap, () => esc(ooLabelText(_livingT()("Could not load"), why)));
        return;
      }
      // The window is stated, never implied: N of M, and a button while more exist.
      if (cap) cap.textContent = d.total ? tf("Showing {n} of {m} changes, newest first.", { n: _livingStreamOffset, m: d.total }) : "";
      if (btn) btn.hidden = _livingStreamOffset >= d.total;
    }

    let _livingStreamMoreErr = null, _livingStreamSeq = 0;   // why the last "Show older changes" page failed, until one succeeds
    async function loadLivingStream(more) {
      const t = _livingT(), tf = _livingTf();
      const box = $("living-stream");
      if (!box) return;
      _livingStreamMoreErr = null;
      const seq = ++_livingStreamSeq;   // only the newest read draws: an older page never lands on a newer list
      if (!more) {
        _livingStreamOffset = 0;
        _livingStreamLast = null;
        const cap = $("living-stream-cap");
        if (cap) cap.textContent = "";   // an older page's failure never stays under a new list
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      }
      try {
        const d = await api(`/api/wiki/lane/changes?limit=${_LIVING_STREAM_PAGE}&offset=${_livingStreamOffset}`);
        if (seq !== _livingStreamSeq) return;
        if (d.measured !== true) {
          _livingStreamLast = { measured: d.measured, reason: d.reason, changes: [], total: 0 };
          renderLivingStream();
          return;
        }
        const changes = d.changes || [];
        if (more && _livingStreamLast) {
          // Appended, not redrawn: a diff opened higher up stays open.
          _livingStreamLast.changes = _livingStreamLast.changes.concat(changes);
          _livingStreamLast.total = d.total;
          if (changes.length) box.insertAdjacentHTML("beforeend", livingStreamRowsHtml(changes, t, tf));
        } else {
          _livingStreamLast = { measured: true, reason: null, changes: changes.slice(), total: d.total };
          box.innerHTML = livingStreamRowsHtml(changes, t, tf);
        }
        _livingStreamOffset += d.count;
        _livingStreamCap();
      } catch (e) {
        if (seq !== _livingStreamSeq) return;
        if (more && _livingStreamLast) { _livingStreamMoreErr = e.message; _livingStreamCap(); return; }
        // The failure line replaces the whole list, so nothing is held to redraw over it.
        _livingStreamLast = null;
        ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    async function livingShowDiff(revisionId, btn) {
      const t = _livingT(), tf = _livingTf();
      const box = $("living-diff-" + revisionId);
      if (!box) return;
      if (box.innerHTML) { box.innerHTML = ""; _livingDiffs.delete(Number(revisionId)); if (btn) ooLive(btn, () => t("Show diff")); return; }
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api(`/api/wiki/lane/revisions/${Number(revisionId)}`);
        _livingDiffs.set(Number(revisionId), d);
        box.innerHTML = livingDiffBoxHtml(d, t, tf);
        if (btn) ooLive(btn, () => t("Hide diff"));
      } catch (e) {
        _livingDiffs.delete(Number(revisionId));   // an older payload never redraws over this failure
        ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    function renderLivingPages() {
      const t = _livingT();
      const box = $("living-pages"), d = _livingPagesLast;
      if (!box || !d) return;
      const pages = (d.pages || []).filter((p) => p.watched !== false);
      box.innerHTML = pages.length
        ? pages.map((p) => `<button class="tiny secondary living-page" data-on-click="openWikiTC(${Number(p.id)}, ${esc(JSON.stringify(String(p.title || "")))}, ${esc(JSON.stringify(String(p.wiki || "")))})"`
            + ` title="${esc(t("See this page's tracked revision history — the stored edits, newest first, with each diff."))}">`
            + `${esc(p.wiki ? p.wiki + " · " : "")}${esc(p.title || "?")} <span class="muted">${esc(String(p.revisions || 0))}</span></button>`).join(" ")
        : `<div class="muted">${esc(t("No pages tracked yet. Add them in Settings → Wikipedia."))}</div>`;
    }

    async function loadLivingPages() {
      const box = $("living-pages");
      if (!box) return;
      try {
        _livingPagesLast = await api("/api/wiki/pages");
        renderLivingPages();
      } catch (e) {
        _livingPagesLast = null;
        ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    function renderLivingLaw() {
      const t = _livingT();
      const box = $("living-law-changes"), d = _livingLawLast;
      if (!box || !d) return;
      // The tracker's own caveat, visible (informed consent): a mirror, not the law.
      box.innerHTML = (d.caveat ? `<p class="card-caveat">${esc(t(d.caveat))}</p>` : "")
        + livingLawRowsHtml(d.changes, t);
    }

    // The evolution surface (row G) loads beside the change stream, not inside it: the
    // stream is one fetch with its own failure line, and each panel below has its own.
    function loadLawEvolution() {
      _wireLawEvolution();
      loadLawWeek();
      loadLivingLawDocs();
      loadLawFloor();
      loadLawThesauri();
      loadLawAmendMap();
      loadLawVelocity();
    }
    let _livingLawSeq = 0;
    async function loadLivingLaw() {
      const t = _livingT();
      const box = $("living-law-changes");
      if (!box) return;
      _livingLawLast = null;   // the last list never redraws over the Loading line
      const seq = ++_livingLawSeq;   // only the newest read draws
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api("/api/law/changes?limit=50");
        if (seq !== _livingLawSeq) return;
        _livingLawLast = d;
        renderLivingLaw();
      } catch (e) {
        if (seq !== _livingLawSeq) return;
        _livingLawLast = null;
        ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    // ---- 0.5 row G: the law evolution surface (brief S05-07) ------------------------ //
    // Every block reads what this machine stored; none of them fetches from the web, so
    // none passes the network consent gate (invariant #14 gates egress, not local reads).
    // Each keeps its last payload so a language switch redraws without a request, and
    // each prints its method and caveat VISIBLY (informed consent), never on hover only.
    let _lawWeekLast = null, _lawDocsLast = null, _lawPitLast = null, _lawTopicLast = null, _lawMapLast = null;
    let _lawReader = null, _wikiReader = null, _lawTc = null;

    // The one dating vocabulary, worded once for every surface (src/law/versions.py).
    function lawDatingWords(dating, t) {
      if (dating === "official") return t("as the document states it");
      if (dating === "observed") return t("dated by observation — this instance saw the text on this day; the source stated no date of its own");
      return t("recorded before this app tracked how the date was determined");
    }
    function lawSpan(h, tf) {
      return h.valid_to
        ? tf("from {from} until {until}", { from: h.valid_from || "—", until: h.valid_to })
        : tf("from {from} (the newest held)", { from: h.valid_from || "—" });
    }
    function lawMethodHtml(d, t) {
      return (d.caveat ? `<p class="card-caveat">${esc(t(d.caveat))}</p>` : "")
        + (d.method ? `<p class="hint">${esc(t(d.method))}</p>` : "");
    }

    function _wireLawEvolution() {
      const pit = $("law-pit-form");
      if (pit && !pit._wired) {
        pit._wired = true;
        pit.addEventListener("submit", (e) => { e.preventDefault(); lawPitSearch(); });
      }
      const topic = $("law-topic-form");
      if (topic && !topic._wired) {
        topic._wired = true;
        topic.addEventListener("submit", (e) => { e.preventDefault(); lawTopicCompare(); });
      }
      const docs = $("living-law-docs");
      if (docs && !docs._wired) {
        docs._wired = true;
        docs.addEventListener("click", (e) => {
          const b = e.target.closest && e.target.closest("[data-law-doc]");
          if (b) openLawVersions(Number(b.getAttribute("data-law-doc")));
        });
      }
    }

    // -- analytic 5: what changed this week in the laws I follow --
    function renderLawWeek() {
      const t = _livingT(), tf = _livingTf();
      const box = $("living-law-week"), d = _lawWeekLast;
      if (!box || !d) return;
      const rows = (d.items || []).map((i) => `<div class="living-row">`
        + `<a href="${esc(i.reader_url)}" target="_blank" rel="noopener">${esc(i.title || "?")}</a>`
        + ` <span class="muted">${ooCountryCell(i.jurisdiction)}${i.language ? " · " + ooLangCell(i.language) : ""}</span>`
        // Row 1531: a return to an earlier text brought no new version; it is named, never counted as one.
        + (i.changes > (i.went_back || 0) ? ` · ${esc(tf("{n} new versions captured", { n: fmtNum(i.changes - (i.went_back || 0), 0) }))}` : "")
        + (i.newest_went_back_to ? ` · ${esc(tf("Went back to its text of {date}", { date: livingWhen(i.newest_went_back_to, t) }))}` : "")
        + (i.went_back > (i.newest_went_back_to ? 1 : 0) ? ` · ${esc(tf("Times it went back to an earlier text: {n}", { n: fmtNum(i.went_back, 0) }))}` : "")
        // R1136: versions that only reordered the text are named beside the count.
        + (i.reordered ? ` <span class="pill warn">${esc(tf("{k} with lines only moved or reordered", { k: fmtNum(i.reordered, 0) }))}</span>` : "")
        + ` · <span class="muted">${esc(livingWhen(i.newest, t))}</span></div>`).join("");
      box.innerHTML = (rows || `<div class="muted">${esc(tf("Nothing you follow changed in the last {n} days.", { n: d.window_days }))}</div>`)
        + `<p class="hint">${esc(tf("{n} documents followed · {from} to {to}", { n: fmtNum(d.followed_documents, 0), from: d.window_from, to: d.window_to }))}</p>`
        + lawMethodHtml(d, t);
    }
    async function loadLawWeek() {
      const box = $("living-law-week");
      if (!box) return;
      try { _lawWeekLast = await api("/api/law/this-week?days=7"); renderLawWeek(); }
      catch (e) { _lawWeekLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }

    // -- point-in-time search (Q916) --
    function renderLawPit() {
      const t = _livingT(), tf = _livingTf();
      const box = $("law-pit-results"), d = _lawPitLast;
      if (!box || !d) return;
      if (d.status === "no-lane") { box.innerHTML = `<div class="muted">${esc(t(d.reason))}</div>`; return; }
      const cov = d.coverage || {};
      const head = `<p class="hint">${esc(d.on
        ? tf("{n} versions in force on {day} contain these words, in {docs} documents.", { n: fmtNum(d.matched || 0, 0), day: d.on, docs: fmtNum(d.documents || 0, 0) })
        : tf("{n} stored versions contain these words, in {docs} documents.", { n: fmtNum(d.matched || 0, 0), docs: fmtNum(d.documents || 0, 0) }))}</p>`;
      const covLine = cov.versions_total != null
        ? `<p class="hint">${esc(tf("Searched {searched} of {total} stored versions; {missing} cannot be searched (no stored text, or no version key); {pending} are still being indexed.", {
            searched: fmtNum(cov.versions_searchable || 0, 0), total: fmtNum(cov.versions_total || 0, 0),
            missing: fmtNum(cov.versions_without_text || 0, 0), pending: fmtNum(cov.versions_pending || 0, 0) }))}</p>`
        : "";
      const hits = (d.hits || []).map((h) => {
        const others = (h.other_languages || []).map((o) => o.id != null
          ? `<a href="/api/law/documents/${Number(o.id)}/view" target="_blank" rel="noopener">${ooLangCell(o.language)}</a>`
          : `<span class="muted">${ooLangCell(o.language)}</span>`).join(" ");
        return `<div class="living-row" data-i18n-dyn>`
          + `<a href="${esc(h.reader_url)}" target="_blank" rel="noopener">${esc(h.title || "?")}</a>`
          + ` <span class="muted">${ooCountryCell(h.jurisdiction)}${h.language ? " · " + ooLangCell(h.language) : ""}</span>`
          + `<div>${esc(lawSpan(h, tf))} <span class="muted">(${esc(lawDatingWords(h.dating, t))})</span>`
          + (h.current ? ` · ${esc(t("the newest held version"))}` : "") + `</div>`
          + `<div class="muted" style="unicode-bidi:plaintext">${esc(h.snippet || "")}</div>`
          + (others ? `<div>${esc(t("Also tracked in"))} ${others}</div>` : "")
          + `</div>`;
      }).join("");
      box.innerHTML = head + covLine + (hits || `<div class="muted">${esc(t("No held version contains these words on that day."))}</div>`)
        + (d.truncated ? `<p class="hint">${esc(t("More versions matched than are shown; narrow the words."))}</p>` : "")
        + lawMethodHtml(d, t);
    }
    let _lawPitSeq = 0;
    async function lawPitSearch() {
      const t = _livingT();
      const box = $("law-pit-results"), q = ($("law-pit-q") || {}).value || "", on = ($("law-pit-on") || {}).value || "";
      if (!box) return;
      _lawPitLast = null;   // the last results never redraw over the prompt or the Loading line
      const seq = ++_lawPitSeq;   // a read still in flight never draws over a newer prompt or search
      if (!q.trim()) { ooLiveHtml(box, () => `<div class="muted">${esc(t("Type the words to find."))}</div>`); return; }
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api(`/api/law/versions/search?q=${encodeURIComponent(q)}` + (on ? `&on=${encodeURIComponent(on)}` : ""));
        if (seq !== _lawPitSeq) return;
        _lawPitLast = d;
        renderLawPit();
      } catch (e) { if (seq !== _lawPitSeq) return; _lawPitLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }

    // -- the documents list and the ONE version reader (Q918 + note) --
    function renderLivingLawDocs() {
      const t = _livingT();
      const box = $("living-law-docs"), d = _lawDocsLast;
      if (!box || !d) return;
      const docs = d.documents || [];
      box.innerHTML = docs.length
        ? docs.map((x) => `<button type="button" class="tiny secondary living-page" data-law-doc="${Number(x.id)}"`
            + ` title="${esc(t("Compare this document's stored versions side by side."))}">`
            + `${ooCountryCell(x.jurisdiction)} · ${esc(x.title || "?")} <span class="muted">${esc(String(x.revisions || 0))}</span></button>`).join(" ")
        : `<div class="muted">${esc(t("No legal documents tracked yet."))}</div>`;
    }
    async function loadLivingLawDocs() {
      const box = $("living-law-docs");
      if (!box) return;
      try { _lawDocsLast = await api("/api/law/documents"); renderLivingLawDocs(); }
      catch (e) { _lawDocsLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }
    // -- the language coverage floor (v0.6.0 row C, S1; Q912): where each floor country stands --
    // Every country in the dated floor file (all three bases counted and labelled) is in ONE of four states, never a
    // blank: "No eligible source" is a state, the one that says research is owed. Counts and lists only -- a share of the
    // floor would be a coverage claim the report refuses to make. zh is its own line (the standing Q911 emphasis).
    //: The countries whose publisher's own list of laws this build can read (src/law/lists.py; a test holds the two together).
    const _LAW_COLLECT_COUNTRIES = new Set(["de"]);
    const _LAW_FLOOR_ORDER = ["tracked", "verified-not-yet-tracked", "unverified", "no-eligible-source", "unchecked"];
    function lawFloorStateWords(state, t) {
      if (state === "tracked") return t("Tracked here");
      if (state === "verified-not-yet-tracked") return t("Portal listed, not tracked");
      if (state === "unverified") return t("Not verified");
      if (state === "no-eligible-source") return t("No eligible source");
      if (state === "unchecked") return t("Not looked up");
      return String(state); // a state this build does not know is shown as sent, never mapped onto the nearest known word
    }
    function lawFloorStateWhy(state, t) {
      if (state === "tracked") return t("This install holds at least one law document that states this country.");
      if (state === "verified-not-yet-tracked") return t("A law portal is listed for this country, but no copy of a law that states this country is stored yet. Each country's line says how the portal is known: being listed does not mean that this app can read it.");
      if (state === "unverified") return t("A law source is listed for this country and nothing recorded a check of it.");
      if (state === "no-eligible-source") return t("The catalogue lists no law source for this country yet: research to do, not a statement that none exists.");
      if (state === "unchecked") return t("The law catalogue could not be read, so this country was not looked up.");
      return "";
    }
    // How the country's portal is known, and since when (Q924, row 1377). A basis this build does not know is shown as sent.
    function lawPortalEvidenceWords(e, t, tf) {
      if (!e) return "";
      const date = e.as_of || "—";
      if (e.basis === "live") return tf("portal read by this app on {date}", { date });
      if (e.basis === "fixture") return tf("format read from a stored sample ({date}), the portal itself never read by this app", { date });
      if (e.basis === "fetched") return tf("portal opened once during research ({date}), never read by this app", { date });
      if (e.basis === "search-verified") return tf("portal known from a search result ({date}), never read by this app", { date });
      if (e.basis === "none") return t("no check of the portal recorded, never read by this app");
      return String(e.basis);
    }
    function lawFloorBasisWords(basis, t) {
      if (basis === "official") return t("official language");
      if (basis === "de-facto") return t("de-facto language");
      if (basis === "regional") return t("regional language");
      return String(basis);
    }
    // The states a payload carries, in the known order and then any this build does not know, in the order sent: a state the
    // client cannot name is still a state, and dropping it would leave counts that no longer add up to the countries.
    // ``unchecked`` is shown only when something is in it (it exists only when the catalogue could not be read). A state sent as
    // null was never looked up (row 272: the catalogue could not be read): it is left out, never drawn as 0 -- its countries are
    // all counted under "Not looked up", and the caveat above the tally says why.
    function lawFloorStatesIn(sizes) {
      if (!sizes || typeof sizes !== "object") return [];
      const known = _LAW_FLOOR_ORDER.filter((st) => st in sizes && sizes[st] !== null && (sizes[st] > 0 || st !== "unchecked"));
      return known.concat(Object.keys(sizes).filter((st) => !_LAW_FLOOR_ORDER.includes(st) && sizes[st] !== null));
    }
    function lawFloorCountsHtml(counts, t) {
      return lawFloorStatesIn(counts)
        .map((st) => `<span title="${esc(lawFloorStateWhy(st, t))}">${esc(lawFloorStateWords(st, t))} <b>${esc(String(counts[st]))}</b></span>`)
        .join(" · ");
    }
    // Why the floor file gave no country, from its read state (row 279: present | absent | empty | unreadable; the error is a
    // class name or a short English description such as "not a mapping (list)", never a path, and is shown as data).
    // A shown value carries dir="ltr", which isolates it, so its colon or brackets do not move in an RTL sentence. Row 317: these replace the report's English reason sentence, which named the config path as prose.
    // A state this build has no sentence for keeps the general one and is shown as sent.
    function lawFloorUnreadHtml(read, t) {
      const st = read && typeof read === "object" ? String(read.state || "") : "";
      if (st === "absent") return esc(t("The file that lists the floor's countries is missing, so nothing is counted."));
      if (st === "empty") return esc(t("The file that lists the floor's countries lists no country, so nothing is counted."));
      const general = st === "unreadable"
        ? esc(t("The file that lists the floor's countries could not be read, so nothing is counted."))
        : esc(t("The language floor could not be read, so nothing is counted.")) + (st && st !== "present" ? ` <code dir="ltr">${esc(st)}</code>` : "");
      return general + (read && read.error ? " " + ooLabelHtml(esc(t("Error")), `<code dir="ltr">${esc(String(read.error))}</code>`) : "");
    }
    function livingLawFloorHtml(d, t, tf) {
      const f = d && d.floor;
      if (!f) return `<div class="muted">${esc(t("This build reports no language floor."))}</div>`;
      if (!f.by_state || !f.languages) {
        // Row 319: the floor file gave no country AND the catalogue could not be read: both are said, the catalogue's
        // error as data, never one hiding the other.
        const cat = f.catalog_reason
          ? `<p class="card-caveat">${esc(t("The law catalogue could not be read either."))} `
            + `${ooLabelHtml(esc(t("Error")), `<code dir="ltr">${esc(String(f.catalog_reason))}</code>`)}</p>` : "";
        return `<div class="muted">${lawFloorUnreadHtml(f.floor, t)}</div>${cat}`;
      }
      const status = String(f.verification_status || "");
      // The status is the floor file's own free text: "drafted..." is the one form any shipped file has used, and it is
      // said as a caveat. Any other value is the file's words, shown as data inside the translated frame (row 317).
      const caveat = /^drafted/.test(status)
        ? `<p class="card-caveat">${esc(t("The list of countries was drafted from memory and has not been checked online yet, so these counts run over a list that is not settled."))}</p>`
        : `<p class="hint">${status
          ? esc(tf("Status of the list of countries: {status}", { status: "\u0001" })).replace("\u0001", () => `<code dir="ltr">${esc(status)}</code>`)
          : esc(t("The list of countries states no verification status."))}</p>`;
      // The catalogue's read error is the report's own detail text (an English sentence naming the file and the error's class,
      // never a path): data, under
      // the translated sentence, never prose glued onto it (row 317).
      const unchecked = f.state !== "checked"
        ? `<p class="card-caveat">${esc(t("The law catalogue could not be read, so only what is tracked here is counted."))}`
          + `${f.reason ? " " + ooLabelHtml(esc(t("Error")), `<code dir="ltr">${esc(String(f.reason))}</code>`) : ""}</p>` : "";
      const head = `<p class="hint">${esc(tf("{n} countries on the floor · list dated {date}", { n: String(f.countries), date: f.as_of || "—" }))}</p>`;
      const stateOf = {};
      const sizes = {};
      for (const st of Object.keys(f.by_state)) {
        if (f.by_state[st] === null) { sizes[st] = null; continue; } // never looked up: absent, not an empty state
        const members = Array.isArray(f.by_state[st]) ? f.by_state[st] : [];
        sizes[st] = members.length;
        for (const cc of members) stateOf[cc] = st;
      }
      const tally = lawFloorStatesIn(sizes)
        .map((st) => `<div class="living-row"><span title="${esc(lawFloorStateWhy(st, t))}">${esc(lawFloorStateWords(st, t))}</span>`
          + ` <b>${esc(String(sizes[st]))}</b></div>`).join("");
      // A state this build does not know sorts after the known ones, never first. Within a state the server's order holds
      // (R679: population reached from the operator's dated table, else by code), so the browser never re-sorts by code.
      const rank = (cc) => { const i = _LAW_FLOOR_ORDER.indexOf(stateOf[cc]); return i < 0 ? _LAW_FLOOR_ORDER.length : i; };
      const pos = {};
      for (const st of Object.keys(f.by_state)) (Array.isArray(f.by_state[st]) ? f.by_state[st] : []).forEach((cc, i) => { pos[cc] = i; });
      const at = (cc) => (cc in pos ? pos[cc] : Infinity);
      const evidence = {};
      for (const basis of Object.keys(f.portal_evidence || {}))
        for (const day of Object.keys(f.portal_evidence[basis] || {}))
          for (const cc of f.portal_evidence[basis][day] || []) evidence[cc] = { basis, as_of: day };
      const langRow = (r) => {
        const members = [];
        for (const basis of ["official", "de-facto", "regional"]) for (const cc of (r[basis] || [])) members.push({ cc, basis });
        members.sort((a, b) => rank(a.cc) - rank(b.cc) || at(a.cc) - at(b.cc) || (a.cc < b.cc ? -1 : 1));
        const contested = new Set(r.contested || []);
        const list = members.map((m) => `<div>${ooCountryCell(m.cc)} <span class="muted">${esc(lawFloorBasisWords(m.basis, t))}`
          + `${contested.has(m.cc) ? " · " + esc(t("contested")) : ""}</span> · ${esc(lawFloorStateWords(stateOf[m.cc], t))}`
          + `${stateOf[m.cc] !== "tracked" && evidence[m.cc] ? ` <span class="muted">(${esc(lawPortalEvidenceWords(evidence[m.cc], t, tf))})</span>` : ""}`
          // Row 1366: a country with nothing tracked had nothing to press. The Law view's own add form opens with it chosen.
          + `${stateOf[m.cc] === "tracked" ? "" : ` <a href="#" data-on-click="lawAddFor(${esc(JSON.stringify(ooCountryCode(m.cc)))}); return false">${esc(t("add a law"))}</a>`
            + (_LAW_COLLECT_COUNTRIES.has(String(m.cc).toLowerCase()) ? ` · <a href="#" data-on-click="lawCollectShow(); return false">${esc(t("collect its laws"))}</a>` : "")}</div>`).join("");
        const name = typeof ooLangName === "function" ? ooLangName(r.language, r.language) : r.language;
        const openAttr = r.language === "zh" ? " open" : ""; // a flag for the markup, not a language value shown on screen
        return `<details class="living-row"${openAttr}><summary>${ooLangCell(r.language)} ${esc(name)} · `
          + `${lawFloorCountsHtml(r.states, t)} · <span class="muted">${esc(tf("{n} tracked documents in this language", { n: String(r.documents || 0) }))}</span></summary>`
          + `<div class="living-floor-countries">${list}`
          + `${r.contested && r.contested.length ? `<p class="hint">${esc(t("A contested row is counted and labelled, not dropped: the language's status in that country is disputed."))}</p>` : ""}`
          + `</div></details>`;
      };
      // zh first and on its own line, with the territories its seed list names beside it (they are not on the floor).
      const rows = f.languages.slice().sort((a, b) => (b.language === "zh") - (a.language === "zh"));
      const beyond = f.zh_beyond_floor
        ? Object.keys(f.zh_beyond_floor).map((cc) => `${ooCountryCell(cc)} ${esc(lawFloorStateWords(f.zh_beyond_floor[cc], t))}`).join(" · ") : "";
      const zhNote = beyond
        ? `<p class="hint">${ooLabelHtml(esc(t("Named by the Chinese seed list but not on the floor (the floor excludes territories)")), beyond)}</p>` : "";
      const many = f.many_country_sources
        ? Object.keys(f.many_country_sources).reduce((n, k) => n + Object.keys(f.many_country_sources[k] || {}).length, 0) : 0;
      const unplaced = f.unplaced_documents ? Object.keys(f.unplaced_documents).reduce((n, k) => n + (Number(f.unplaced_documents[k]) || 0), 0) : 0;
      const byPop = f.order && f.order.by === "population";
      const notes = `<p class="hint">${esc(byPop
        ? tf("Each country is in exactly one state. Only law sources count: an IP office or a court-decision site does not. Within a state the countries are listed by population reached ({source}, {date}); any the table lacks follow by code. These are counts of countries, never a share of anything.", { source: String(f.order.source || "—"), date: f.order.as_of ? ooIsoDate(f.order.as_of) : "—" })
        : t("Each country is in exactly one state. Only law sources count: an IP office or a court-decision site does not. Within a state the countries are listed by code; ordering by population reached waits for a dated population table. These are counts of countries, never a share of anything."))}</p>`
        + (many ? `<p class="hint">${esc(tf("{n} sources that serve many countries at once are credited to no single country.", { n: String(many) }))}</p>` : "")
        + (unplaced ? `<p class="hint">${esc(tf("{n} tracked documents state no country and are credited to none.", { n: String(unplaced) }))}</p>` : "");
      // "Tracked here" needs a stored copy that states its country, so a listed law may not show here; the add form asks for the country (row 1366).
      const gap = `<p class="card-caveat">${esc(t("A country that is not marked “Tracked here” may still have a law in the list: it is marked only once a copy of a law that states this country is stored on this computer. A law you add by its URL in Governments → Law counts for the country you choose there."))}</p>`;
      return caveat + gap + unchecked + head + tally + rows.map(langRow).join("") + zhNote + notes;
    }
    let _lawFloorLast = null;
    function renderLawFloor() {
      const box = $("living-law-floor");
      if (!box || !_lawFloorLast) return;
      box.innerHTML = livingLawFloorHtml(_lawFloorLast, _livingT(), _livingTf());
    }
    async function loadLawFloor() {
      const box = $("living-law-floor");
      if (!box) return;
      try {
        // The diagnostics member's own report, read from this machine (loopback, no egress): one source of truth.
        const env = await api("/api/diagnostics/law-coverage");
        _lawFloorLast = { floor: ((env && env.data) || {}).floor };
        renderLawFloor();
      } catch (e) { _lawFloorLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }
    function openLawVersions(id) {
      const host = $("law-tc-versions");
      if (!host || typeof ooVersionReader !== "function") return;
      const doc = ((_lawDocsLast && _lawDocsLast.documents) || []).find((x) => x.id === id);
      _lawTc = { id, title: doc ? doc.title : "" };
      const ttl = $("law-tc-title");
      if (ttl) ttl.textContent = doc ? `${ooCountryCode(doc.jurisdiction)} · ${doc.title}` : "";
      const base = `/api/law/documents/${Number(id)}`;
      if (_lawReader) _lawReader.load(base);
      else _lawReader = ooVersionReader(host, base, { onLanguage: (other) => openLawVersions(other) });
      const sec = $("law-tc");
      if (sec && typeof sec.scrollIntoView === "function") sec.scrollIntoView({ block: "start" });
    }
    // The Wikipedia panel's tracked page gets the SAME reader (called by openWikiTC).
    function livingMountWikiVersions(pageId) {
      const host = $("wiki-tc-versions");
      if (!host || typeof ooVersionReader !== "function" || pageId == null) return;
      const base = `/api/wiki/pages/${Number(pageId)}`;
      if (_wikiReader) _wikiReader.load(base);
      else _wikiReader = ooVersionReader(host, base, {});
    }

    // -- the topic thesauri built on this computer (R737, row 119) --
    // Only a file whose format and SHA-256 hold is ever used; every other state is said, with the server's reason in
    // the hover. The release date is shown as the publisher gave it, never judged old: no age has been ruled stale.
    function lawThesaurusWords(x, t, tf) {
      const st = x && x.state;
      if (st === "ok") {
        const n = Number(x.n_concepts) || 0;
        return tf("ready: release {vintage}, {n} concepts", {
          vintage: String(x.vintage || "—"), n: typeof fmtNum === "function" ? fmtNum(n, 0) : String(n) });
      }
      if (st === "missing") return t("not built on this computer yet: scripts/thesaurus_build.py builds it");
      if (st === "unreadable") return t("set aside: not a file this version can read");
      if (st === "old_format") return t("set aside: built by an older version, build it again");
      if (st === "hash_mismatch") return t("set aside: the file changed after it was built, build it again");
      if (st === "unverified") return t("set aside: its build summary is missing, so it cannot be checked");
      return String(st); // a state this build does not know is shown as sent, never mapped onto the nearest known word
    }
    // The hover: the server's reason as a translated template with its parameters (file names, hash prefixes, an
    // error's class name), so it reads in the reader's language; the English text only when no template came.
    function lawThesaurusWhy(x, tf) {
      if (x && x.reason_key && x.reason_params && typeof x.reason_params === "object") return tf(String(x.reason_key), x.reason_params);
      return x && x.reason ? String(x.reason) : "";
    }
    function livingThesauriHtml(d, t, tf) {
      const list = d && Array.isArray(d.thesauri) ? d.thesauri : [];
      if (!list.length) return "";
      const ready = list.filter((x) => x && x.state === "ok").length;
      // A file set aside opens the fold: its reason is something to read now, not one click away.
      const aside = list.some((x) => x && x.state !== "ok" && x.state !== "missing");
      const rows = list.map((x) => { const why = lawThesaurusWhy(x, tf); return `<li${why ? ` title="${esc(why)}"` : ""}>`
        + `${ooLabelHtml(esc(String(x.name || x.scheme || "")), esc(lawThesaurusWords(x, t, tf)))}</li>`; }).join("");
      return `<details class="hint"${aside ? " open" : ""}><summary>`
        + `${esc(tf("Topic thesauri on this computer: {ok} of {n} ready to use", { ok: String(ready), n: String(list.length) }))}`
        + `</summary><ul>${rows}</ul></details>`;
    }
    let _lawThesauriLast = null;
    function renderLawThesauri() {
      const box = $("law-thesauri");
      if (!box || !_lawThesauriLast) return;
      box.innerHTML = livingThesauriHtml(_lawThesauriLast, _livingT(), _livingTf());
    }
    async function loadLawThesauri() {
      const box = $("law-thesauri");
      if (!box) return;
      try { _lawThesauriLast = await api("/api/law/thesauri"); renderLawThesauri(); }  // loopback: a read of the data folder
      catch (e) { _lawThesauriLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }

    // -- analytic 3: a topic across jurisdictions --
    function renderLawTopic() {
      const t = _livingT();
      const box = $("law-topic-results"), d = _lawTopicLast;
      if (!box || !d) return;
      if (d.status === "no-lane") { box.innerHTML = `<div class="muted">${esc(t(d.reason))}</div>`; return; }
      const rows = (d.rows || []).map((r) => `<tr><td>${ooCountryCell(r.jurisdiction)}</td>`
        + `<td>${esc(fmtNum(r.versions_matching, 0))}</td><td>${esc(fmtNum(r.documents_matching, 0))}</td>`
        + `<td>${esc(fmtNum(r.documents_current_matching, 0))}</td><td>${esc(fmtNum(r.tracked_documents, 0))}</td></tr>`).join("");
      box.innerHTML = (rows
        ? `<table class="living-table"><thead><tr><th>${esc(t("Jurisdiction"))}</th><th>${esc(t("Versions containing it"))}</th>`
          + `<th>${esc(t("Documents containing it"))}</th><th>${esc(t("In the newest held version"))}</th><th>${esc(t("Documents tracked"))}</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<div class="muted">${esc(t("No tracked law contains these words."))}</div>`) + lawMethodHtml(d, t);
    }
    let _lawTopicSeq = 0;
    async function lawTopicCompare() {
      const t = _livingT();
      const box = $("law-topic-results"), q = ($("law-topic-q") || {}).value || "";
      if (!box) return;
      _lawTopicLast = null;   // the last results never redraw over the prompt or the Loading line
      const seq = ++_lawTopicSeq;   // a read still in flight never draws over a newer prompt or search
      if (!q.trim()) { ooLiveHtml(box, () => `<div class="muted">${esc(t("Type the words to find."))}</div>`); return; }
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api(`/api/law/topics?q=${encodeURIComponent(q)}`);
        if (seq !== _lawTopicSeq) return;
        _lawTopicLast = d; renderLawTopic();
      } catch (e) { if (seq !== _lawTopicSeq) return; _lawTopicLast = null; ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT())); }
    }

    // -- analytic 4: amendment activity on the equal-area map, with its vintage --
    async function renderLawAmendMap() {
      const t = _livingT(), tf = _livingTf();
      const d = _lawMapLast, host = $("law-amend-map");
      if (!d || !host) return;
      const vint = $("law-amend-vintage");
      if (vint) {
        vint.textContent = d.newest_capture
          ? tf("Amendments captured from {from} to {to}. The newest capture counted: {newest}.", { from: ooIsoDate(d.window_from), to: ooIsoDate(d.window_to), newest: ooIsoDate(d.newest_capture) })
          : tf("No amendment was captured from {from} to {to}.", { from: ooIsoDate(d.window_from), to: ooIsoDate(d.window_to) });
      }
      const off = $("law-amend-off");
      if (off) {
        off.innerHTML = (d.not_on_the_map || []).length
          ? `<p class="hint">${esc(ooLabelText(t("Not on the map (not a country)"), d.not_on_the_map.map((r) =>
              tf("{j}: {n} amendments, {docs} documents tracked", { j: ooCountryCode(r.jurisdiction), n: fmtNum(r.amendments, 0), docs: fmtNum(r.tracked_documents, 0) })).join(" · ")))}</p>`
          : "";
      }
      if (typeof ooMap !== "function") return;
      const names = {};
      Object.keys(d.values || {}).forEach((iso) => { names[iso] = typeof ooRegionName === "function" ? ooRegionName(iso) : iso; });
      await ooMap(host, {
        values: d.values || {}, names,
        label: t("Amendments captured"),
        valueLabel: (iso, v) => tf("{n} amendments captured · {docs} documents tracked", { n: fmtNum(v, 0), docs: fmtNum((d.tracked_documents || {})[iso] || 0, 0) }),
        caveat: t(d.caveat),
      });
      host.insertAdjacentHTML("beforeend", `<p class="hint">${esc(t(d.method))}</p>`);
    }
    // Analytic 2 (Q914): captured versions per jurisdiction per month. Folded; the short caveat is the first line
    // inside the fold, next to the counts; method and the long caveat one more click away. Counts only: no rate, no
    // ranking, every jurisdiction and every month listed (never truncated).
    let _lawVelocityLast = null;
    function lawVelocityHtml(d, t, tf) {
      if (!d) return "";
      const series = Array.isArray(d.series) ? d.series : [];
      const rows = series.map((s) => `<div class="living-row">${ooCountryCell(s.jurisdiction)} `
        + `<span>${esc(tf("{n} versions captured · {docs} documents tracked", { n: _livingCount((s.points || []).reduce((a, p) => a + (Number(p.count) || 0), 0)), docs: _livingCount(s.tracked_documents || 0) }))}</span>`
        + `<div class="hint">${(s.points || []).map((p) => `${esc(String(p.period))}: <b>${esc(_livingCount(p.count))}</b>`).join(" · ")}</div></div>`).join("");
      const total = series.reduce((a, s) => a + (s.points || []).reduce((b, p) => b + (Number(p.count) || 0), 0), 0);
      return `<details class="living-row"><summary>${esc(t("Captured versions per month, by jurisdiction"))} · <b>${esc(_livingCount(total))}</b></summary>`
        + `<p class="card-caveat">${esc(t(d.caveat_short || ""))}</p>`
        + (rows || `<div class="muted">${esc(t("No version has been captured after a first capture yet."))}</div>`)
        + (d.excluded_baseline_captures ? `<p class="hint">${esc(tf("First captures left out: {n}", { n: _livingCount(d.excluded_baseline_captures) }))}</p>` : "")
        + `<details><summary class="hint">${esc(t("Method"))}</summary><p class="hint">${esc(t(d.method || ""))}</p><p class="hint">${esc(t(d.caveat || ""))}</p></details>`
        + `</details>`;
    }
    function renderLawVelocity() {
      const host = $("law-velocity");
      if (!host || !_lawVelocityLast) return;
      // The outer fold and its nested Method fold keep their own open state across a repaint.
      const was = Array.from(host.querySelectorAll("details")).map((d) => d.open);
      host.innerHTML = lawVelocityHtml(_lawVelocityLast, _livingT(), _livingTf());
      host.querySelectorAll("details").forEach((d, i) => { if (was[i]) d.open = true; });
    }
    async function loadLawVelocity() {
      const host = $("law-velocity");
      if (!host) return;
      try { _lawVelocityLast = await api("/api/law/amendment-velocity?period=month"); renderLawVelocity(); }
      catch (e) { _lawVelocityLast = null; ooLiveHtml(host, () => _livingFailHtml(e.message, _livingT())); }
    }

    async function loadLawAmendMap() {
      const host = $("law-amend-map");
      if (!host) return;
      try { _lawMapLast = await api("/api/law/amendment-map?days=365"); await renderLawAmendMap(); }
      catch (e) { _lawMapLast = null; ooLiveHtml(host, () => _livingFailHtml(e.message, _livingT())); }
    }

    function repaintLawEvolutionFromCache() {
      renderLawWeek(); renderLivingLawDocs(); renderLawFloor(); renderLawPit(); renderLawThesauri(); renderLawTopic(); renderLawVelocity();
      const tc = $("law-tc-title");
      if (tc && _lawTc && !_lawTc.title) tc.textContent = "";
      void renderLawAmendMap();
    }

    function renderLivingMaps() {
      const box = $("living-osm-regions"), d = _livingMapsLast;
      if (!box || !d) return;
      box.innerHTML = livingMapRowsHtml(d.downloads, _livingT());
    }

    async function loadLivingMaps() {
      const box = $("living-osm-regions");
      if (!box) return;
      try {
        _livingMapsLast = await api("/api/geo/downloads");
        renderLivingMaps();
      } catch (e) {
        _livingMapsLast = null;
        ooLiveHtml(box, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    // A language switch (app-boot.js): every panel redraws from the payload it last drew
    // and re-opens what the reader had open -- the stream diffs (from the payloads they
    // were opened with) and the law folds (by change id). NEVER a fetch: a diff whose
    // payload is not held (still loading, or failed) is left closed rather than re-asked.
    function repaintLivingFromCache() {
      const t = _livingT(), tf = _livingTf();
      renderLivingOverview();
      const stream = $("living-stream");
      if (stream && _livingStreamLast) {
        const open = [];
        stream.querySelectorAll('[id^="living-diff-"]').forEach((box) => {
          const id = Number(box.id.slice("living-diff-".length));
          if (box.innerHTML && _livingDiffs.has(id)) open.push(id);
        });
        renderLivingStream();
        open.forEach((id) => {
          const box = $("living-diff-" + id);
          if (!box) return;
          box.innerHTML = livingDiffBoxHtml(_livingDiffs.get(id), t, tf);
          const btn = stream.querySelector(`button[data-diff-rev="${id}"]`);
          if (btn) btn.textContent = t("Hide diff");
        });
      }
      renderLivingPages();
      const law = $("living-law-changes");
      if (law && _livingLawLast) {
        const open = new Set([...law.querySelectorAll("details[data-change-id][open]")]
          .map((el) => el.getAttribute("data-change-id")));
        renderLivingLaw();
        law.querySelectorAll("details[data-change-id]").forEach((el) => {
          if (open.has(el.getAttribute("data-change-id"))) el.open = true;
        });
      }
      renderLivingMaps();
      repaintWikiCompareFromCache();
      if (typeof repaintLawEvolutionFromCache === "function") repaintLawEvolutionFromCache();
    }

    // --- One held Wikipedia version, read before it is added (R52) --------------------
    // The Wikipedia lane's search finds texts the corpus does not hold: a changed page's
    // latest and previous text (WARM) and the earlier versions of the pages the stream
    // follows. A hit opens THAT version here, and «Add to corpus» adds it as one article,
    // one click per version: the lane's texts never become articles by themselves (Q719).
    // The renderers are pure (payload, t, tf) -> HTML, driven in node
    // (tests/lane_version_node_test.js); openLaneVersion and laneVersionAdd alone touch
    // the DOM, and their network is loopback.
    const _LANE_WHICH = {
      latest: "latest text held",
      previous: "previous text held",
      earlier: "earlier version",
      newest: "newest version",
    };
    // A token outside the four is shown as the server sent it, never mapped onto the
    // nearest known word (the rule Living's change kinds follow).
    function laneWhichText(which, t) {
      return _LANE_WHICH[which] ? t(_LANE_WHICH[which]) : String(which || "");
    }

    // A held version as "edition · which text · date": the one line a palette row and a
    // Search tab row both carry, so the two cannot describe one hit two ways.
    function laneHitSub(it, t) {
      return [it.edition || "", laneWhichText(it.which, t), ooIsoDate(it.revised_at)]
        .filter(Boolean).join(" · ");
    }

    // The command palette's rows for the lane's hits: beside the corpus hits, marked as
    // Wikipedia, each opening THAT version. `run` only opens the dialog below.
    function laneOmniRows(lane, t) {
      const items = (lane && lane.available && Array.isArray(lane.items)) ? lane.items : [];
      return items.map((it) => ({
        label: it.title || ("#" + it.page_id),
        sub: laneHitSub(it, t),
        run: () => openLaneVersion(it.source, it.owner_id, it.revid),
      }));
    }

    function laneVersionMetaHtml(d, t, tf) {
      return esc([
        d.edition || "",
        laneWhichText(d.which, t),
        d.revised_at ? livingWhen(d.revised_at, t) : "",
        tf("revision {revid}", {revid: d.revid}),
      ].filter(Boolean).join(" · "));
    }

    // Visible by default, never behind a toggle: where this text lives, and what adding it
    // does. The newest version of a followed page is already the corpus article.
    // A version of a page you track (R54) lives in the tracker's own store, not in the lane's
    // texts, and its notes say so in the tracker's words.
    function laneVersionNotesHtml(d, t) {
      const tracked = d.source === "tracked";
      const notes = [d.newest_followed
        ? t(tracked
          ? "This is the newest version of a page you track. Your corpus already holds it as an article."
          : "This is the newest version of a page the stream follows. Your corpus already holds it as an article.")
        : t(tracked
          ? "Stored on this machine by the page tracker (Track now), not in your corpus. Adding it creates one article for this exact version."
          : "Held on this machine by the Wikipedia lane, not in your corpus. Adding it creates one article for this exact version.")];
      if (d.deleted) notes.push(t("The page has been deleted on Wikipedia since. Its text stays here."));
      return notes.map((n) => `<div class="hint">${esc(n)}</div>`).join("");
    }

    // Invariant #6: the outbound link's visible text IS the full address, and the
    // capture-phase guard (#7) still confirms before it opens.
    function laneVersionOutHtml(d, t) {
      if (!d.url) return "";
      return `<div class="muted small">${esc(t("The transparent outbound link — its text is the full address; opening it leaves this machine:"))}</div>`
        + `<a href="${esc(safeUrl(d.url))}" target="_blank" rel="noopener noreferrer" dir="ltr" style="word-break:break-all">${esc(d.url)}</a>`;
    }

    // What «Add to corpus» did. Every outcome that names an article links to it in the
    // local reader, so "already there" is one click from the article it means.
    function laneAddedHtml(r, t) {
      const said = {
        created: "Added to your corpus as its own article.",
        exists: "This version is already in your corpus.",
        same_text: "Your corpus already holds an article with exactly these words.",
        "skipped-empty-after-strip": "Nothing to add: no text is left once the wiki markup is removed.",
      }[r && r.status];
      const words = said ? t(said) : String((r && r.status) || "");
      const link = (r && r.article_id != null)
        ? ` <a href="/api/articles/${encodeURIComponent(r.article_id)}/view" target="_blank" rel="noopener">${esc(t("Open it in the reader"))}</a>`
        : "";
      return `<div class="note${r && r.status === "created" ? " ok" : ""}">${esc(words)}${link}</div>`;
    }

    // The routes' named refusals, in words; anything else is the server's own message.
    function laneFailText(e, t) {
      const said = {
        "not-held": "This version is no longer held on this machine.",
        "no-title": "The lane holds no title for this page, and an article needs one.",
        "lane-unreadable": "The Wikipedia lane could not be read just now.",
        "lane-never-run": "The Wikipedia lane has not run on this machine yet.",
      }[e && e.detail];
      return said ? t(said) : String((e && e.message) || e || "");
    }

    let _laneVersionLast = null;   // what the dialog drew: {d, added, failed, busy}
    let _laneVersionSeq = 0;       // a later open supersedes an earlier one still loading
    let _laneVersionWired = false;
    function _laneVersionWire() {
      if (_laneVersionWired || !$("lane-version")) return;
      _laneVersionWired = true;
      $("lv-close").addEventListener("click", () => $("lane-version").close());
      $("lv-add").addEventListener("click", () => laneVersionAdd());
    }

    function renderLaneVersion() {
      const s = _laneVersionLast;
      if (!s || !$("lane-version")) return;
      const t = _livingT(), tf = _livingTf(), d = s.d;
      $("lv-title").textContent = d.title || ("#" + d.page_id);
      $("lv-meta").innerHTML = laneVersionMetaHtml(d, t, tf);
      $("lv-notes").innerHTML = laneVersionNotesHtml(d, t);
      $("lv-text").textContent = d.text || "";
      $("lv-out").innerHTML = laneVersionOutHtml(d, t);
      $("lv-result").innerHTML = s.added ? laneAddedHtml(s.added, t)
        : (s.failed ? `<div class="note err">${esc(laneFailText(s.failed, t))}</div>` : "");
      $("lv-add").disabled = Boolean(s.added || s.busy);
    }

    async function openLaneVersion(source, ownerId, revid) {
      const dlg = $("lane-version");
      if (!dlg) return;
      _laneVersionWire();
      const t = _livingT(), seq = ++_laneVersionSeq;
      _laneVersionLast = null;
      $("lv-title").textContent = t("Loading…");  // row 1042: the dialog is named by this heading when it opens
      $("lv-meta").textContent = "";
      ["lv-notes", "lv-out", "lv-result"].forEach((id) => { $(id).innerHTML = ""; });
      $("lv-text").textContent = "";
      $("lv-add").disabled = true;
      if (!dlg.open) dlg.showModal();
      const q = new URLSearchParams({source: String(source), owner_id: String(ownerId), revid: String(revid)});
      try {
        const d = await api("/api/wiki/lane/version?" + q.toString());
        if (seq !== _laneVersionSeq) return;
        _laneVersionLast = {d, added: null, failed: null, busy: false};
        renderLaneVersion();
      } catch (e) {
        if (seq !== _laneVersionSeq) return;
        $("lv-title").textContent = "";  // no "Loading…" left above the failure
        $("lv-meta").innerHTML = `<div class="note err">${esc(laneFailText(e, t))}</div>`;
      }
    }

    // ONE version, on one click: the route adds it only when the lane still holds it, and
    // answers "already there" rather than storing a second copy.
    async function laneVersionAdd() {
      const s = _laneVersionLast;
      if (!s || s.added || s.busy) return;
      s.busy = true; s.failed = null;
      renderLaneVersion();
      try {
        s.added = await api("/api/wiki/lane/add-to-corpus", {method: "POST",
          body: JSON.stringify({source: s.d.source, owner_id: s.d.owner_id, revid: s.d.revid})});
        _laneSearchNoteAdded(s.d, s.added);
      } catch (e) {
        s.failed = e;
      } finally {
        s.busy = false;
        if (_laneVersionLast === s) renderLaneVersion();
      }
    }

    // A language switch (app-boot.js) redraws the open dialog from what it holds, never a
    // fetch: its lines are composed with t()/tf(), out of the i18n walker's reach.
    function repaintLaneVersionFromCache() {
      const dlg = $("lane-version");
      if (dlg && dlg.open && _laneVersionLast) renderLaneVersion();
    }

    // --- The Search tab's Wikipedia section (R52) -------------------------------------
    // The one search box's other half. The Search tab searches the lane's held texts with
    // the same words and lists them BESIDE the corpus's results, marked as Wikipedia and
    // never ranked into them: two BM25 scores from two indexes are not one scale. What was
    // searched is said with every answer, above its hits, so an empty list never reads as
    // «Wikipedia does not say this» (R52's owed line). The corpus's filters -- the source,
    // language and time boxes, and the query's source:, author:, url:, tag: and title:= --
    // describe ARTICLES and never reach these texts; whenever one is set the section says
    // so rather than letting a filtered corpus list sit beside an unfiltered one unmarked.
    // Pure renderers first, driven in node like the ones above.

    // A snippet arrives as PARTS (lane_search.snippet), each carrying its own text, so no
    // offset is counted by a browser that counts characters differently from the server.
    function laneSnippetHtml(parts) {
      if (!Array.isArray(parts)) return "";
      return parts.map((p) => ((p && p.hit) ? `<mark>${esc(p.text)}</mark>` : esc((p && p.text) || ""))).join("");
    }

    // "en 10, fr 2": each edition with its pages, in the reader's own list punctuation.
    function _laneEditionsText(rows) {
      return ooListJoin((rows || []).map((r) => _ltrIsolate(r.edition) + " " + r.pages));
    }

    // What the search looked through: the texts THIS machine holds, per edition, and what
    // it could not look at yet. Counted from the route's `coverage`, never from the hits.
    function laneCoverageHtml(c, t) {
      if (!c) return "";
      const changed = c.changed_pages || {}, stream = c.stream_pages || {}, tracked = c.tracked_pages || {};
      const lines = [];
      if (changed.pages) {
        lines.push(ooLabelText(t("Other changed pages, by their latest and previous texts"),
          `${changed.pages} (${_laneEditionsText(changed.editions)})`));
      }
      if (stream.pages) {
        lines.push(ooLabelText(t("Pages the stream has followed, by their older versions"),
          `${stream.pages} (${_laneEditionsText(stream.editions)})`));
      }
      if (tracked.pages) {
        lines.push(ooLabelText(t("Pages you track, by their earlier stored versions"),
          `${tracked.pages} (${_laneEditionsText(tracked.editions)})`));
      }
      if (!lines.length) lines.push(t("The Wikipedia lane holds no text yet."));
      if (c.pending) lines.push(ooLabelText(t("Texts waiting to be indexed, not searched yet"), c.pending));
      if (c.failed) lines.push(ooLabelText(t("Texts set aside because they could not be read"), c.failed));
      if (c.warm_enabled === false) lines.push(t("Fetching other changed pages is off. Texts already fetched are kept."));
      return `<div class="hint">${esc(t("Searched only the texts the Wikipedia lane holds on this machine, not Wikipedia itself:"))}</div>`
        + `<ul class="hint lane-cov">${lines.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>`;
    }

    function _laneKey(it) { return `${it.source}:${it.owner_id}:${it.revid}`; }

    // One hit. Its title opens THAT version to read first; «Add to corpus» adds it, one
    // version per click. `st` is the section's state: what was added, failed, is in flight.
    function laneHitHtml(it, st, t) {
      const key = _laneKey(it);
      const added = (st && st.added) ? st.added[key] : null;
      const failed = (st && st.failed) ? st.failed[key] : null;
      const busy = Boolean(st && st.busy && st.busy[key]);
      const at = `data-source="${esc(it.source)}" data-owner="${esc(it.owner_id)}" data-revid="${esc(it.revid)}"`;
      const snip = laneSnippetHtml(it.snippet);
      const out = added ? laneAddedHtml(added, t)
        : (failed ? `<div class="note err">${esc(laneFailText(failed, t))}</div>` : "");
      return `<li class="living-row">`
        + `<div class="living-row-head"><button type="button" class="linkish" data-lane-open ${at}`
        + ` title="${esc(t("Read this version before adding it"))}">${esc(it.title || ("#" + it.page_id))}</button>`
        + `<span class="muted small">${esc(laneHitSub(it, t))}</span>`
        + `<button type="button" class="secondary tiny lane-add" data-lane-add ${at}${(added || busy) ? " disabled" : ""}>`
        + `${esc(t("Add to corpus"))}</button></div>`
        + (snip ? `<div class="small lane-snip" dir="auto">${snip}</div>` : "")
        + out + `</li>`;
    }

    // The whole section from its state. "" hides it: no words to search for, or the app
    // is locked and the corpus's search already says so.
    function laneSearchHtml(st, t, tf) {
      if (!st) return "";
      const head = `<h3>${esc(t("Wikipedia texts held on this machine"))}</h3>`;
      if (st.loading) return head + `<div class="hint">${esc(t("Loading…"))}</div>`;
      if (st.error) return head + `<div class="note err">${esc(laneFailText(st.error, t))}</div>`;
      const d = st.d;
      if (!d) return "";
      if (!d.available) {
        if (d.reason === "locked") return "";
        const said = {
          sqlite_too_old: "This system's SQLite is too old for the search index of these texts: it needs version 3.43 or newer.",
          index_not_built: "The search index of these texts is built the next time the Wikipedia lane runs.",
        }[d.reason];
        return head + `<div class="hint">${esc(said ? t(said) : laneFailText({detail: d.reason, message: d.reason}, t))}</div>`;
      }
      if (d.error === "query_invalid") {
        return head + `<div class="hint">${esc(t("These texts were not searched: their index could not read this query."))}</div>`;
      }
      if (d.total == null) return "";
      const items = Array.isArray(d.items) ? d.items : [];
      const count = d.total > items.length
        ? tf("{n} result(s) (showing {shown})", {n: d.total, shown: items.length})
        : tf("{n} result(s)", {n: d.total});
      const filtered = st.filtered || (Array.isArray(d.fields_not_applied) && d.fields_not_applied.length);
      const list = items.length
        ? `<ul class="lane-hits">${items.map((it) => laneHitHtml(it, st, t)).join("")}</ul>`
        : `<div class="muted">${esc(t("None of the texts the Wikipedia lane holds contains these words."))}</div>`;
      return head
        + `<div class="hint">${esc(count)}</div>`
        + laneCoverageHtml(d.coverage, t)
        + (filtered ? `<div class="hint">${esc(t("Your filters apply to the corpus only: these Wikipedia texts were searched by the words alone."))}</div>` : "")
        + list
        + `<div class="card-caveat">${esc(t("Older versions are found by the lines a later edit removed. A search whose words sit partly in kept lines and partly in removed ones finds neither version."))}</div>`;
    }

    let _laneSearchLast = null;   // what the section shows: {q, d, filtered, added, failed, busy}
    let _laneSearchSeq = 0;       // a later search supersedes an earlier one still loading
    let _laneSearchWired = false;
    function _laneSearchWire() {
      const host = $("search-lane");
      if (_laneSearchWired || !host) return;
      _laneSearchWired = true;
      // ONE delegated listener: the rows are redrawn on every answer and language switch.
      host.addEventListener("click", (ev) => {
        const b = ev.target.closest("button[data-source]");
        if (!b || !host.contains(b) || b.disabled) return;
        const source = b.dataset.source, ownerId = Number(b.dataset.owner), revid = Number(b.dataset.revid);
        if (b.hasAttribute("data-lane-add")) laneSearchAdd(source, ownerId, revid);
        else openLaneVersion(source, ownerId, revid);
      });
    }

    function renderLaneSearch() {
      const host = $("search-lane");
      if (!host) return;
      const html = laneSearchHtml(_laneSearchLast, _livingT(), _livingTf());
      host.innerHTML = html;
      host.hidden = !html;
    }

    // doSearch hands over the Search tab's words and whether a corpus-only filter is set,
    // and never awaits this: the corpus's list never waits for the lane's.
    async function searchLaneHits(q, filtered) {
      if (!$("search-lane")) return;
      _laneSearchWire();
      const seq = ++_laneSearchSeq;
      const words = String(q || "").trim();
      _laneSearchLast = words ? {q: words, loading: true, filtered: Boolean(filtered)} : null;
      renderLaneSearch();
      if (!words) return;
      let st;
      try {
        const d = await api("/api/wiki/lane/search?" + new URLSearchParams({q: words}).toString());
        st = {q: words, d, filtered: Boolean(filtered), added: {}, failed: {}, busy: {}};
      } catch (e) {
        st = {q: words, error: e, filtered: Boolean(filtered)};
      }
      if (seq !== _laneSearchSeq) return;
      _laneSearchLast = st;
      renderLaneSearch();
    }

    // ONE version per click, named by the row's own attributes: the version that row shows.
    async function laneSearchAdd(source, ownerId, revid) {
      const s = _laneSearchLast;
      if (!s || !s.added) return;
      const key = `${source}:${ownerId}:${revid}`;
      if (s.added[key] || s.busy[key]) return;
      s.busy[key] = true;
      delete s.failed[key];
      renderLaneSearch();
      try {
        s.added[key] = await api("/api/wiki/lane/add-to-corpus", {method: "POST",
          body: JSON.stringify({source, owner_id: ownerId, revid})});
      } catch (e) {
        s.failed[key] = e;
      } finally {
        delete s.busy[key];
        if (_laneSearchLast === s) renderLaneSearch();
      }
    }

    // An add made in the version window shows on that version's row here too.
    function _laneSearchNoteAdded(d, r) {
      const s = _laneSearchLast;
      if (!s || !s.added || !d || !r) return;
      const key = _laneKey(d);
      if (((s.d && s.d.items) || []).some((it) => _laneKey(it) === key)) {
        s.added[key] = r;
        renderLaneSearch();
      }
    }

    // A language switch (app-boot.js) redraws the section from what it holds, never a fetch.
    function repaintLaneSearchFromCache() {
      if (_laneSearchLast) renderLaneSearch();
    }

    // --- One item across editions, and the most-viewed pages beside the press (Q712's 4-5) ---
    // Both read what this machine already holds: the page walk's rows (an edition's own size
    // and Wikidata item per page), the stream's recorded changes, and the once-a-day top-viewed
    // list. Nothing here fetches. The renderers are pure (payload, t, tf) -> HTML, driven in
    // node (tests/wiki_compare_node_test.js); an absence is named with its reason and an
    // unknown change count is never drawn as 0. No figure is derived from two others: a size
    // spread is the two sizes, an attention row is two counts in two units side by side.
    const _WIKI_DIV_STATES = {
      "walk-never-ran": "The walk has not run for this edition.",
      "none-after-complete-walk": "The walk finished this edition and found no page for this item.",
    };

    function _wikiEdCell(edition) {
      return typeof ooLangCell === "function" ? ooLangCell(edition, { cls: "pill" }) : esc(String(edition));
    }

    const _WIKI_LANE_STATES = {
      "lane-never-run": "The Wikipedia lane has not run on this machine yet.",
      "lane-unreadable": "The Wikipedia lane could not be read just now.",
    };
    function _wikiLaneStateHtml(d, t) {
      return (d && Object.prototype.hasOwnProperty.call(_WIKI_LANE_STATES, d.reason))
        ? `<div class="muted">${esc(t(_WIKI_LANE_STATES[d.reason]))}</div>` : "";
    }

    // "Q42: 5 changes, found in 3 editions", one button per suggested item.
    function wikiDivCandidatesHtml(d, t, tf) {
      if (d && Object.prototype.hasOwnProperty.call(_WIKI_LANE_STATES, d.reason)) return "";
      const items = (d && d.candidates && Array.isArray(d.candidates.items)) ? d.candidates.items : [];
      if (!items.length) {
        return `<div class="hint">${esc(t("No suggestion yet: the walk has not linked any page the stream recorded a change for to a Wikidata item."))}</div>`;
      }
      const days = d.candidates.window_days;
      return `<div class="hint">${esc(tf("Items whose pages the stream recorded the most changes for in the last {n} days:", { n: days }))}</div>`
        + `<div class="row wiki-div-cands">${items.map((c) => `<button type="button" class="secondary tiny" data-div-qid="${esc(c.qid)}"`
          + ` title="${esc(t("Compare this item across the editions you follow."))}">`
          + `${esc(tf("{qid}: {n} changes, found in {m} editions", { qid: c.qid, n: _livingCount(c.changes_in_window), m: _livingCount(c.editions_found) }))}</button>`).join("")}</div>`;
    }

    function _wikiDivStateText(r, t, tf) {
      if (Object.prototype.hasOwnProperty.call(_WIKI_DIV_STATES, r.state)) return t(_WIKI_DIV_STATES[r.state]);
      if (r.state === "walk-incomplete") {
        const w = r.walk || {};
        return typeof w.edition_articles === "number"
          ? tf("The walk has not finished this edition ({seen} of {total} pages), so the item may be there.",
            { seen: _livingCount(w.pages_seen), total: _livingCount(w.edition_articles) })
          : tf("The walk has not finished this edition ({seen} pages so far), so the item may be there.",
            { seen: _livingCount(w.pages_seen) });
      }
      // A state outside the known four is shown as the server sent it, never mapped.
      return String(r.state || "?");
    }

    // The bar's length is the size over the LARGEST size on screen, from a zero baseline:
    // a length, never a ratio shown as a number. The exact figure sits beside it.
    function _wikiDivRowHtml(r, t, tf, max) {
      if (r.state !== "found") {
        return `<tr><td>${_wikiEdCell(r.edition)}</td><td colspan="4" class="muted">${esc(_wikiDivStateText(r, t, tf))}</td></tr>`;
      }
      const bar = (typeof r.length_bytes === "number" && max > 0)
        ? `<span class="wiki-size-bar" aria-hidden="true"><i style="width:${Math.max(1, Math.round(100 * r.length_bytes / max))}%"></i></span>` : "";
      const size = typeof r.length_bytes === "number"
        ? `<span title="${esc(tf("{n} bytes of wikitext, read when the walk reached the page.", { n: fmtNum(r.length_bytes, 0) }))}">${esc(humanBytes(r.length_bytes))}</span>${bar}`
        : `<span class="muted">${esc(t("unknown"))}</span>`;
      const changes = r.stream_recorded
        ? esc(_livingCount(r.changes_in_window))
        : `<span class="muted" title="${esc(t("The live stream has recorded nothing for this edition on this machine, so the count is unknown, not zero."))}">${esc(t("unknown"))}</span>`;
      return `<tr><td>${_wikiEdCell(r.edition)}</td><td dir="auto">${esc(r.title || ("#" + r.page_id))}</td>`
        + `<td>${size}</td><td class="muted small">${esc(livingWhen(r.read_at, t))}</td><td>${changes}</td></tr>`;
    }

    function wikiDivergenceHtml(d, t, tf) {
      if (!d) return "";
      if (d.reason === "no-item-chosen") return "";
      if (Object.prototype.hasOwnProperty.call(_WIKI_LANE_STATES, d.reason)) return _wikiLaneStateHtml(d, t);
      if (d.reason === "qid-invalid") {
        return `<div class="note err">${esc(t("That is not a Wikidata item. Write Q followed by a number, for example Q42."))}</div>`;
      }
      const rows = Array.isArray(d.editions) ? d.editions : [];
      const head = d.measured
        ? ""
        : `<div class="muted">${esc(tf("The walk has not found {qid} in any edition it has read.", { qid: d.qid }))}</div>`;
      if (!rows.length) return head + (d.caveat ? `<div class="card-caveat">${esc(t(d.caveat))}</div>` : "");
      const max = rows.reduce((m, r) => (r.state === "found" && typeof r.length_bytes === "number" ? Math.max(m, r.length_bytes) : m), 0);
      const table = `<div class="wiki-table-wrap"><table class="living-table"><thead><tr><th>${esc(t("Edition"))}</th><th>${esc(t("Page"))}</th>`
        + `<th>${esc(t("Size"))}</th><th>${esc(t("Read"))}</th><th>${esc(tf("Changes in the last {n} days", { n: d.window_days }))}</th></tr></thead>`
        + `<tbody>${rows.map((r) => _wikiDivRowHtml(r, t, tf, max)).join("")}</tbody></table></div>`;
      const span = (d.n_sized >= 2 && d.smallest && d.largest)
        ? `<div class="hint">${esc(tf("Smallest: {small}, {smallSize}. Largest: {large}, {largeSize}.", {
          small: ooLangCode(d.smallest.edition) || d.smallest.edition, smallSize: humanBytes(d.smallest.length_bytes),
          large: ooLangCode(d.largest.edition) || d.largest.edition, largeSize: humanBytes(d.largest.length_bytes) }))}</div>` : "";
      return `<h4>${esc(d.qid)}</h4>` + head + table + span
        + `<div class="hint">${esc(t(d.method))}</div>`
        + `<div class="card-caveat">${esc(t(d.caveat))}</div>`;
    }

    function wikiAttentionHtml(d, t, tf) {
      if (!d) return "";
      if (d.reason === "no-top-list-yet") {
        return `<div class="muted">${esc(t("No list of most-viewed pages has been read yet. The live stream reads one edition's list a day while it runs."))}</div>`;
      }
      if (!d.measured) return _wikiLaneStateHtml(d, t);
      const rows = Array.isArray(d.rows) ? d.rows : [];
      const cell = (n, why) => (typeof n === "number"
        ? esc(_livingCount(n))
        : `<span class="muted" title="${esc(why === "unsearchable"
          ? t("Not counted: this title has no words the search index can match, for example a bare punctuation mark.")
          : t("Not counted: the count ran out of time before reaching this row."))}">${esc(t("not counted"))}</span>`);
      const body = rows.map((r) => `<tr><td>${esc(r.rank == null ? "" : _livingCount(r.rank))}</td><td dir="auto">${esc(r.title)}</td>`
        + `<td>${esc(typeof r.views === "number" ? _livingCount(r.views) : "")}</td><td>${cell(r.press_day, r.not_counted)}</td><td>${cell(r.press_7d, r.not_counted)}</td></tr>`).join("");
      const cap = tf("Top {n} of the {edition} list for {day}.", { n: _livingCount(d.n), edition: ooLangCode(d.edition) || d.edition, day: d.day });
      const skipped = (d.skipped
        ? `<div class="hint">${esc(tf("{n} row(s) were not counted: the count ran out of time.", { n: _livingCount(d.skipped) }))}</div>` : "")
        + (d.unsearchable
          ? `<div class="hint">${esc(tf("{n} title(s) have no words the search index can match, so they were not counted.", { n: _livingCount(d.unsearchable) }))}</div>` : "");
      return `<div class="hint">${esc(cap)}</div>`
        + `<div class="wiki-table-wrap"><table class="living-table"><thead><tr><th>${esc(t("Rank"))}</th><th>${esc(t("Page"))}</th><th>${esc(t("Views that day"))}</th>`
        + `<th title="${esc(t("Articles in your corpus that mention the title as a phrase and were published on that UTC day."))}">${esc(t("Articles that day"))}</th>`
        + `<th title="${esc(t("The same count for the seven days ending on that day."))}">${esc(t("Articles in 7 days"))}</th></tr></thead>`
        + `<tbody>${body}</tbody></table></div>` + skipped
        + `<div class="hint">${esc(t(d.method))}</div>`
        + `<div class="card-caveat">${esc(t(d.caveat))}</div>`;
    }

    let _wikiDivLast = null;   // {q, d}
    let _wikiDivCands = null;  // the last suggestions the route gave (it answers them only with no item)
    let _wikiAttLast = null;   // {d}
    let _wikiCompareWired = false;
    function _wikiCompareWire() {
      if (_wikiCompareWired) return;
      const form = $("wiki-div-form");
      if (!form) return;
      _wikiCompareWired = true;
      form.addEventListener("submit", (e) => { e.preventDefault(); loadWikiDivergence(($("wiki-div-q") || {}).value || ""); });
      const cands = $("wiki-div-cands");
      if (cands) cands.addEventListener("click", (e) => {
        const b = e.target.closest && e.target.closest("[data-div-qid]");
        if (!b) return;
        const q = $("wiki-div-q");
        if (q) q.value = b.getAttribute("data-div-qid");
        loadWikiDivergence(b.getAttribute("data-div-qid"));
      });
      const att = $("wiki-att-tools");
      if (att) att.addEventListener("click", (e) => {
        if (e.target.closest && e.target.closest("[data-att-refresh]")) loadWikiAttention(_wikiAttEdition(), true);
      });
      if (att) att.addEventListener("change", (e) => {
        if (e.target && e.target.id === "wiki-att-edition") loadWikiAttention(e.target.value, true);
      });
    }

    function _wikiAttEdition() {
      const sel = $("wiki-att-edition");
      return sel ? sel.value : "";
    }

    function renderWikiDivergence() {
      const t = _livingT(), tf = _livingTf();
      const cands = $("wiki-div-cands"), out = $("wiki-div-result");
      if (cands) cands.innerHTML = _wikiDivCands ? wikiDivCandidatesHtml(_wikiDivCands, t, tf) : "";
      // Nothing held yet (a read in flight, or failed): the line drawn there is left to its own hold.
      if (out && _wikiDivLast) out.innerHTML = wikiDivergenceHtml(_wikiDivLast.d, t, tf);
    }

    // With no item it asks only for the suggestions; with one it reads that item across editions.
    async function loadWikiDivergence(q) {
      _wikiCompareWire();
      const t = _livingT();
      const out = $("wiki-div-result");
      const words = String(q || "").trim();
      try {
        const d = await api("/api/wiki/lane/divergence" + (words ? "?" + new URLSearchParams({ qid: words }).toString() : ""));
        _wikiDivLast = { q: words, d };
        if (d.candidates || Object.prototype.hasOwnProperty.call(_WIKI_LANE_STATES, d.reason)) _wikiDivCands = d;
        renderWikiDivergence();
      } catch (e) {
        _wikiDivLast = null;
        if (out) ooLiveHtml(out, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    let _wikiAttPending = false, _wikiAttSeq = 0, _wikiAttWant = "";
    function renderWikiAttention() {
      const t = _livingT(), tf = _livingTf();
      const tools = $("wiki-att-tools"), out = $("wiki-att-result");
      const d = _wikiAttLast && _wikiAttLast.d;
      if (tools) {
        const withList = (d && Array.isArray(d.with_list)) ? d.with_list : [];
        // While a read is in flight the select keeps the edition asked for, so Refresh asks for it again.
        const pick = (_wikiAttPending && _wikiAttWant) || (d && d.edition) || "";
        tools.innerHTML = (withList.length > 1
          ? `<select id="wiki-att-edition" aria-label="${esc(t("Edition"))}">${withList.map((e) =>
            `<option value="${esc(e)}"${e === pick ? " selected" : ""}>${esc((typeof ooLangCode === "function" && ooLangCode(e)) || e)}</option>`).join("")}</select> ` : "")
          + `<button type="button" class="secondary tiny" data-att-refresh>${esc(t("Refresh"))}</button>`;
      }
      // A read in flight or failed: the line drawn there is left to its own hold.
      if (out && d && !_wikiAttPending) out.innerHTML = wikiAttentionHtml(d, t, tf);
    }

    async function loadWikiAttention(edition, force) {
      _wikiCompareWire();
      if (_wikiAttLast && !force) { renderWikiAttention(); return; }
      const t = _livingT();
      const out = $("wiki-att-result");
      const seq = ++_wikiAttSeq;   // only the newest read draws, and only it ends the pending state
      _wikiAttPending = true; _wikiAttWant = edition || "";
      if (out) ooLiveHtml(out, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api("/api/wiki/lane/attention" + (edition ? "?" + new URLSearchParams({ edition }).toString() : ""));
        if (seq !== _wikiAttSeq) return;
        _wikiAttLast = { d };
        _wikiAttPending = false;
        renderWikiAttention();
      } catch (e) {
        if (seq !== _wikiAttSeq) return;
        _wikiAttPending = false;
        _wikiAttLast = null;
        if (out) ooLiveHtml(out, () => _livingFailHtml(e.message, _livingT()));
      }
    }

    function repaintWikiCompareFromCache() {
      renderWikiDivergence();
      renderWikiAttention();
    }
