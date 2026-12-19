/*
 * Open Omniscience — the ONE table of hosts this app can reach, per lane.
 * GPL-3.0-or-later.
 *
 * Q1001 + Q1002 (ruled 2026-09-15). The consent popup's hover reads this table,
 * and so does `tests/test_security_endpoint_enumeration.py`, which pins it against
 * the "full set of endpoints the app can reach" table in docs/SECURITY.md. One
 * source of truth, never two lists: a PR that adds a host has to touch this file
 * and that document in the same diff, or the test reddens by name.
 *
 * THE LITERAL BELOW IS STRICT JSON ON PURPOSE. It is valid JS and valid JSON at
 * once, so the Python guard reads exactly what the browser parses — no quoting
 * convention to agree on, no transformation that could silently drop a row. That
 * is why there are no comments, no trailing commas and no bare keys inside it;
 * everything explanatory lives here, above it.
 *
 * NO PROSE IN THE TABLE. Every user-facing sentence is built by app-core.js
 * through OOI18N.t and ships x12, because a hover is a caveat surface and the
 * informed-consent non-negotiable puts every caveat in twelve locales. What the
 * table carries is LITERAL TOKENS ONLY — host names, config paths, settings keys —
 * plus `label`, which is deliberately three things at once: the row name in
 * docs/SECURITY.md, the i18n key, and the lane's identity in the guard. Because
 * `t(lane.label)` is a variable call site, the --max-unkeyed-t-calls ratchet
 * cannot see it; the guard asserts every label has a key in all twelve locales
 * instead, which is the stronger check and the reason the blind spot is safe.
 *
 * NO NETWORK. This file is data. It fetches nothing and calls nothing.
 *
 * Fields:
 *   id         stable machine name (never displayed)
 *   label      the SECURITY.md row name AND the i18n key (see above)
 *   hosts      the hosts this lane can reach, enumerated where enumerable
 *   hostsFrom  config files whose entries ARE the reach, when it is a class
 *   hostCount  distinct hosts across `hostsFrom` — pinned by the guard against
 *              the real files, so it can never quietly go stale
 *   trigger    "pass" | "ride-along" | "click" | "opt-in"
 *   setting    the settings key that switches this lane off, or null -- or an ARRAY
 *              of keys when more than one switch reaches the same hosts. The lane
 *              is then ON while ANY of them is on, and OFF only when every one reads
 *              off: "Official statistics" is reached both by the country-data
 *              ride-along and by the refresh of the figures you subscribed to, and
 *              showing it as "switched off" because one of the two is would hide the
 *              other's egress from the one decision this table informs
 *              (recorded 2026-09-25, R31)
 *   settingFrom which loopback settings payload that key lives in:
 *              "scheduler" | "safety" | "custody"
 *   settingOn  the exact value that means ON, when the key is not a boolean or a
 *              per-pass budget (the custody anchoring mode is the only one)
 *   whenOn     "ask" when the switch only PERMITS a request the operator then makes
 *              by hand, so the lane switched on is listed under "only when you ask
 *              for it", never under "runs on every collection pass". Discover by
 *              topic is the one: its switch unlocks a button, and docs/SECURITY.md
 *              says it is never part of the scheduler (recorded 2026-09-26). The
 *              custody lane has no such field, because once switched on it anchors
 *              every ingested article without a click
 *   noOptOut   true when the code reads a toggle that does not exist as a field,
 *              so the lane cannot be switched off today (recorded 2026-09-16). Only
 *              Markets carries it now: calendars and law gained their fields when
 *              PF07 = a was built (2026-09-30)
 *   settingUnreachable
 *              true when the field DOES exist and is honoured by save_settings,
 *              but PUT /api/scheduler/config's request model does not declare it,
 *              so Pydantic drops it and the endpoint returns 200 having changed
 *              nothing. A different fact from noOptOut, and a worse one: the
 *              operator is told the opt-out succeeded (recorded 2026-09-16). No lane
 *              carries it since PF07 = a declared `auto_track_signals`; the flag and
 *              its hover sentence stay as the disclosure the next such gap needs
 *   fetcher    false when the lane does NOT use the ethical fetcher; the hover
 *              then says what it uses instead
 *   mixed      true on a `fetcher: false` lane where ONE of its hosts does go through
 *              the fetcher (docs/SECURITY.md's "Mixed." rows): the AI lane's installer
 *              check reaches api.github.com through it while the downloads do not. The
 *              hover's transport line then says "mostly direct" rather than claiming
 *              no part of the lane uses the proxy (S04-08's S5, 2026-09-25)
 *   resultSites true when the lane ALSO reaches sites it cannot name in advance: the
 *              ones a search returns. Discover by topic is the one: after the search on
 *              html.duckduckgo.com it visits each result site (its robots.txt, the page,
 *              the feed links the page names) through the ethical fetcher. The row then
 *              says so visibly and the hover names the probes (row 224, R761)
 *   probePaths the feed addresses probed on each of those sites, EXACTLY
 *              src/services/duckduckgo.py:FEED_PROBE_PATHS, pinned by
 *              tests/test_topic_discovery_disclosure_r761.py so the hover cannot drift
 *              from what the code fetches
 *   spawned    true when part of the lane's reach belongs to a PROGRAM this app starts
 *              rather than to a request it makes: the AI lane runs pip, the Hugging Face
 *              downloader and Ollama's own install.sh, whose download of the Ollama
 *              program from ollama.com is a step of the lane, not a fetch of ours. The
 *              hover then says so, and that the app cannot limit where those programs
 *              connect: the hosts listed are what they reach, not a bound this app
 *              enforces (click-through B12)
 */
(function (root) {
  "use strict";

  const OO_NET_LANES = [
    {
      "id": "press",
      "label": "Press collection",
      "hosts": [],
      "hostsFrom": ["configs/sources.yml", "configs/academic_sources.yml", "configs/official_sources.yml", "configs/sources_spectrum.yml", "configs/markets_sources.yml"],
      "hostCount": 9035,
      "trigger": "pass",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "discovery",
      "label": "Source discovery",
      "hosts": ["query.wikidata.org", "www.wikidata.org"],
      "trigger": "ride-along",
      "setting": "world_discovery_per_pass",
      "settingFrom": "scheduler",
      "fetcher": true,
      "candidateTrial": true,
      "trialFeedLinks": 2,
      "sitemapPaths": ["/sitemap.xml", "/sitemap_index.xml"]
    },
    {
      "id": "wikipedia",
      "label": "Wikipedia / Wikimedia",
      "hosts": ["*.wikipedia.org", "stream.wikimedia.org", "wikimedia.org", "ores.wikimedia.org", "dumps.wikimedia.org"],
      "trigger": "ride-along",
      "setting": "wiki_lane_state",
      "settingFrom": "scheduler",
      "settingOn": "running",
      "fetcher": true
    },
    {
      "id": "osm",
      "label": "Maps / OpenStreetMap",
      "hosts": ["download.geofabrik.de", "planet.openstreetmap.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "law",
      "label": "Law",
      "hosts": [],
      "hostsFrom": ["configs/legal_sources.yml", "configs/legal_sources_generated.yml"],
      "hostCount": 309,
      "trigger": "ride-along",
      "setting": "auto_track_law",
      "settingFrom": "scheduler",
      "fetcher": true
    },
    {
      "id": "statistics",
      "label": "Official statistics",
      "hosts": ["api.worldbank.org", "ec.europa.eu", "ourworldindata.org"],
      "trigger": "ride-along",
      "setting": ["country_data_per_pass", "auto_refresh_stat_subscriptions"],
      "settingFrom": "scheduler",
      "fetcher": true
    },
    {
      "id": "markets",
      "label": "Markets & commodities",
      "hosts": ["fred.stlouisfed.org", "www.eia.gov", "www.imf.org", "www.worldbank.org"],
      "trigger": "ride-along",
      "setting": null,
      "noOptOut": true,
      "fetcher": true
    },
    {
      "id": "calendar",
      "label": "Calendars",
      "hosts": ["date.nager.at", "www.openholidaysapi.org", "www.officeholidays.com", "www.calendarlabs.com", "www.hebcal.com", "litcal.johnromanodorazio.com", "worldpublicholiday.com", "fosdem.org", "f1calendar.com", "www.matchesio.com", "www.rocketlaunch.live", "pirate.monkeyness.com", "raw.githubusercontent.com", "jonamarkin.github.io"],
      "trigger": "ride-along",
      "setting": "auto_import_calendars",
      "settingFrom": "scheduler",
      "fetcher": true
    },
    {
      "id": "hazards",
      "label": "Hazard feeds",
      "hosts": ["earthquake.usgs.gov", "www.gdacs.org"],
      "trigger": "ride-along",
      "setting": "auto_track_signals",
      "settingFrom": "scheduler",
      "fetcher": true
    },
    {
      "id": "keyword-rings",
      "label": "Keyword translations",
      "hosts": ["www.wikidata.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "entity-items",
      "label": "Places and people",
      "hosts": ["www.wikidata.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "climate",
      "label": "Climate series",
      "hosts": ["data.giss.nasa.gov", "www.cpc.ncep.noaa.gov", "earthquake.usgs.gov", "raw.githubusercontent.com", "www.ncei.noaa.gov", "noaadata.apps.nsidc.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "ipcc",
      "label": "IPCC reports",
      "hosts": ["www.ipcc.ch"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "medical",
      "label": "Medical papers (PubMed)",
      "hosts": ["ftp.ncbi.nlm.nih.gov"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "medical-crossref",
      "label": "Medical papers: retraction check (Crossref)",
      "hosts": ["api.crossref.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "conflict-ucdp",
      "label": "Conflict events (UCDP)",
      "hosts": ["ucdp.uu.se"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "weather",
      "label": "Weather",
      "hosts": ["archive-api.open-meteo.com"],
      "trigger": "click",
      "setting": null,
      "fetcher": true
    },
    {
      "id": "topic-discovery",
      "label": "Discover by topic",
      "hosts": ["html.duckduckgo.com"],
      "resultSites": true,
      "probePaths": ["/rss", "/rss.xml", "/rss2.xml", "/rss2.0.xml", "/feed", "/feed.xml", "/atom.xml", "/rdf.xml", "/news/rss", "/rss/news", "/rss/feed", "/feed/rss", "/index.rss", "/index.xml", "/index.atom", "/blog/rss", "/blog/feed", "/posts/rss", "/articles/rss"],
      "trigger": "opt-in",
      "setting": "discovery_external_enabled",
      "settingFrom": "safety",
      "whenOn": "ask",
      "fetcher": true
    },
    {
      "id": "ai",
      "label": "Local AI install & weights",
      "hosts": ["api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com", "ollama.com", "huggingface.co", "pypi.org"],
      "trigger": "click",
      "setting": null,
      "fetcher": false,
      "mixed": true,
      "spawned": true
    },
    {
      "id": "update",
      "label": "App updates",
      "hosts": ["api.github.com", "github.com"],
      "trigger": "click",
      "setting": null,
      "fetcher": false,
      "mixed": true,
      "spawned": true
    },
    {
      "id": "mail",
      "label": "Newsletter mailbox",
      "hosts": [],
      "trigger": "click",
      "setting": null,
      "fetcher": false
    },
    {
      "id": "custody",
      "label": "Chain of custody",
      "hosts": ["a.pool.opentimestamps.org", "b.pool.opentimestamps.org", "alice.btc.calendar.opentimestamps.org"],
      "trigger": "opt-in",
      "setting": "anchoring_mode",
      "settingFrom": "custody",
      "settingOn": "opentimestamps",
      "fetcher": false
    }
  ];

  root.OO_NET_LANES = OO_NET_LANES;
  if (typeof module === "object" && module.exports) { module.exports = { OO_NET_LANES }; }
})(typeof globalThis !== "undefined" ? globalThis : this);
