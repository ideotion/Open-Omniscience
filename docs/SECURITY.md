# Security

## Model

Open Omniscience targets a **single local user** on a **Qubes OS Debian AppVM**:

- Binds to **127.0.0.1 only** (loopback). It must never be exposed on a network
  interface; there is intentionally no authentication/RBAC for this deployment.
- **No telemetry, and your library is never uploaded.** What the app does send once you agree to go online is listed, lane by lane, in the table of endpoints below. LLM inference is local (Ollama, HTTP).
- **Article collection** goes through the single ethical fetcher and nothing else:
  robots.txt is honoured and **fail-closed** (if it can't be confirmed, the URL is not
  fetched), per-host rate-limited, identifying User-Agent. As of the v0.0.7 audit
  (finding ETH-01) this includes RSS-feed **discovery** — same fetcher, same guards.
  *Outside* collection the app can also reach the endpoints enumerated below; four of
  them do not use the ethical fetcher and each says so on its own row. **That table is
  the complete answer to "what can this app contact"** — it is derived from the tree by
  a sweep a repo test re-runs, not from anyone's memory.
- **One documented exception, now opt-in** (audit finding ETH-02, gated in 0.0.8 per
  RM-03): *Discover by topic* sends your topic query to **DuckDuckGo** (an external
  service) to find candidate outlets, **then visits each site the search returns** (its
  robots.txt, the result page, the feed links it names and 19 common feed addresses, plus any
  site one of these addresses redirects to) to look for a feed, so each of those sites sees the
  visit too (R761). It is **disabled by default** — the endpoint
  refuses with an honest message until you knowingly enable it in **Settings → Advanced → Safety →
  External topic discovery**, which states plainly that the query leaves your machine
  (`OO_DISCOVERY_EXTERNAL=1` for headless use). It is strictly user-triggered — never
  part of ingestion, the scheduler, or any default path. (The interactive API pages, Swagger at `/docs` and ReDoc at `/redoc`, would make
  your *browser* fetch their assets from `cdn.jsdelivr.net`, `fastapi.tiangolo.com` and, for ReDoc,
  `fonts.googleapis.com`; so they are **off by default** (404) and come back only when a developer starts the
  app with `OO_API_DOCS=1`, the one case where those pages are also exempt from the strict CSP below. The schema
  at `/openapi.json` stays on and fetches nothing. The app itself never fetches any of it.)
- **Every other outbound call is consented and off the default/boot path.** Some are a
  click; several are **ride-alongs that run inside an online collect pass you started**,
  each named below with its own opt-out (or with the honest note that it has none yet).
  The table is the **full set of endpoints the app can reach**, grouped by lane, derived
  from the tree rather than from memory — the sweep that produced it is quoted under *How
  this list is kept true*. Every PR that adds a host adds it **here and to the consent
  popup's hover in the same diff**; `tests/test_security_endpoint_enumeration.py` fails
  otherwise. Last checked **2026-09-26**.

  **One consent, many hosts.** Every offline→online transition passes the ONE consent
  gate (`ensureOnline`, UI invariant #14): the consent popup or, on the first-launch guide's
  last step, the same disclosure shown in the guide. It lists exactly the hosts below, per lane, so that single decision is an informed one. Every row is gated by the airplane
  kill switch, which is enforced **process-wide at the socket level** — not only inside the
  fetcher — so a row that bypasses `EthicalFetcher` still cannot open a socket while
  offline.

  **Transport (Q1014).** Every row marked *ethical fetcher* or *guarded session* goes through the ONE
  `EthicalFetcher` / `guarded_session` path: the kill switch, bounded redirects re-validated
  per hop, the connect-time SSRF check, and the User-Agent rule (R657). **robots.txt
  fail-closed and per-host politeness are the `EthicalFetcher`'s, which fetches articles
  and web pages.** A `guarded_session` that calls a published API or downloads a data or
  dump file (Wikimedia, the climate and statistics datasets, market data) does **not**
  read that host's robots.txt: crawl rules are written for crawlers, and applying them to a
  documented API would wrongly block it. A guarded session that fetches a **page or a document**
  instead (the DuckDuckGo search page, the IPCC report PDFs) reads that host's robots.txt first,
  through the ethical fetcher held to the session's own hosts (`src/safety/fetcher.py:require_robots_allow`),
  and fails closed. Which side each module is on is pinned by
  `tests/test_page_fetching_sessions_read_robots.py`: every module that builds a guarded session is
  listed there with the row below that states its API or data-file exemption, or calls that read, so a
  new one is a decision rather than an accident. Those API sessions follow each service's own stated
  etiquette at the call site, and many are also held to a list of hosts (and, for a host
  that serves many tenants, directories) that a request or a redirect may reach. With protected fetch mode on, that path carries your proxy (e.g. Tor), and
  **a lane never silently downgrades Tor → clearnet** — the fetch is refused and the
  refusal is surfaced. The four rows that do *not* use the ethical fetcher say so, and say
  what they use instead.

  **What "carries your proxy" covers.** A proxy pool (`OO_HTTP_PROXIES`) counts as your
  proxy on both paths, and a host lands on the same pool member whichever path fetches it.
  Every request passes the proxy explicitly, so an `HTTP(S)_PROXY` or `ALL_PROXY` variable
  in your environment cannot replace it. The long-lived fetchers behind markets, hazard
  feeds and manual feed or URL ingest re-read the setting on use, so turning protected mode on, or
  unlocking an encrypted store, reaches them without a restart. Protected mode with no
  usable proxy refuses each request by name (`TransportUnavailable`) instead of connecting
  directly. A download already running when protected mode is switched on does not go on
  over the direct connection it started on: every session checks its transport before each
  request, redirect hop and chunk, so a dump or map download is held at the head of its queue
  (its partial file kept) and a Medical papers run ends, each saying why, until you start it again.
  Collection and every other job that reads pages (the bulk source check, the source and feed preflights, topic
  discovery, markets, hazard feeds, calendars, laws, links you paste) keep to the fetch mode they started under in the same way:
  the check runs at each name lookup, request, redirect hop and piece of a page, the job stops there and says why, no source is
  marked failed or put off for it, and the sources left go first in the next pass, which uses the settings then in force.
  A page request already waiting for a silent site ends at its timeout (30 seconds by default).
  Downloads queued under the direct connection are held too, never started over the proxy
  unasked; one "Resume the queue" click, behind the consent popup, resumes them in order,
  and the button names the transport it resumes over before you click. The other direction
  holds too (R772): switching protected mode off holds every download that began or was
  queued through the proxy, so none goes on over the direct connection without your click. The transport is
  the mode AND the proxy: changing the proxy while protected mode stays on holds them the same way, named "the proxy
  was changed" (the comparison uses a digest of the proxy settings keyed per process, never the address itself, and the queue file
  keeps only whether a proxy was used; after a restart a download queued through a proxy waits for your click, since the app
  can no longer confirm which proxy it was). A resume click
  carries a token of the transport its button named, and is refused if the transport changed since. An OSM update's
  catch-up of several files is one download: a switch between two files ends the run rather
  than moving the rest of it to the proxy. Settings that can no longer be read stop it the
  same way, even when an environment proxy keeps the transport usable. A stopped session is
  never reopened; the long-lived Wikipedia and ORES clients get a new one, built under the
  rules then in force, once the settings read again (R768, R769; `src/safety/transport_watch.py`;
  `tests/test_transport_watch.py`). That new session does not carry on what was running (R772(a)):
  the Wikipedia lane (its change stream, and the drain, page walk, WARM fetches and pageviews
  beside it) is one run approved under the transport in force when it started, and every request
  it makes answers to that run, through whichever session it goes. A change of the transport HOLDS
  the lane with its reason; it is not counted as a connection failure, nothing backs off or
  reconnects, and going online, Start, Run-now or a settings write do not lift it. Only a click on
  the Wikipedia stream button starts it again, after a dialog that names the reason and the
  transport it would use, and the server refuses (409) a click whose transport changed since. A
  "Track now" batch, and the ORES scores inside it, stops at the change by name: the page in hand
  is not stored half-scored, and the rest are not asked over the new transport. The hold is kept
  in memory: the app starts offline after a restart, and going online again is a new approval
  under the transport then in force (`src/wiki/runner.py`, `src/wiki/service.py`;
  `tests/test_wiki_lane_transport_hold.py`). (`src/safety/fetcher.py`; `tests/test_transport_follows_setting.py`.)

  **The hover says how each lane leaves (S04-08's S5).** Every lane in the consent popup's
  hover carries one transport line, taken from the server's reading of the fetch path
  (`transport_summary`, over the same reader both fetch factories use) rather than from
  the stored fields: *direct* with protected mode off, where a stored proxy is not used;
  *through your proxy*; *through your proxy pool, one member per host*; or *none* when
  protected mode is on with no usable proxy, because those fetches are refused. The mail
  and custody rows say they go direct even with protected mode on, and the local-AI row
  says *mostly* direct, because only its installer check is proxied. Settings that could
  not be read never show as direct, and never as "protected mode is on" (row 250, after
  R766): with no proxy named in the computer's environment every fetch is refused and the
  lanes that use the fetcher, the local-AI row and the update row say *none*; with an
  environment proxy the fetcher lanes say they ride it and the hint says it is the
  environment's proxy, the local-AI and update rows say the install or update itself is
  refused, and the mail and custody rows still say they go direct. **A lane whose transport is unavailable
  waits, and says on what:** the Wikipedia stream, the one long-lived lane connection,
  reports *waiting for a connection* with the failure verbatim and keeps retrying; it never
  falls back to a direct connection. A map or dump download held by airplane mode says so
  in the task manager, apart from one you paused and one a restart interrupted.
  (`src/static/app-core.js`; `tests/test_lane_transport.py`,
  `tests/net_lane_transport_node_test.js`, `tests/test_download_paused_by.py`.)

| Lane | Hosts it can reach | Trigger | Transport | Where in the tree |
|---|---|---|---|---|
| **Press collection** | *A class, never enumerable:* the domains of **the sources you have enabled** — **9,035 distinct hosts** across the bundled directory (`configs/sources.yml`, `configs/academic_sources.yml`, `configs/official_sources.yml`, `configs/sources_spectrum.yml`, `configs/markets_sources.yml`), plus every feed or site **you** add. A source is reached at *two* addresses: its `rss_url` when it has one, and `https://<its domain>` for the crawl and the preflight — which is why a sweep for `https://` literals alone sees only 5,425 of them, and why the guard sweeps the scheme-less `domain:` field too. The sub-rungs stay on the source's own domain: sitemap discovery, the bounded crawl rung (`crawl_per_pass`, default 3) and the archive-backfill rung (`archive_backfill_per_pass`, default 5). | The collect pass you start | ethical fetcher | `src/ingest/__init__.py:EthicalFetcher` · `src/ingest/pipeline.py` · `src/ingest/sitemap.py` · `src/ingest/crawl.py` · `src/ingest/archive_backfill.py` · `src/ingest/seed_sources.py` · `src/ingest/crawl.py:crawl_source` and `src/monitoring/preflight.py:_check_one` (the `https://{domain}` synthesis) |
| **Source discovery** | `query.wikidata.org` (the SPARQL endpoint), `www.wikidata.org` (the Action API, for entity enrichment) | **Ride-along, default on** — `world_discovery_per_pass` defaults to **2**; set it to `0` to stop it. Candidate *qualification* (`qualification_per_pass`, default 5) reaches the candidate's own domain, i.e. the press class: for a candidate with no feed, its `/robots.txt`, its home page `https://<domain>/` (a redirect off the site refused at the hop), at most 2 feed links that page names on the same site (the same host, `www.` ignored, so a subdomain is another site; `TRIAL_FEED_LINKS_MAX`; a link to another site is counted, never fetched, and no feed address is guessed), the articles such a feed lists on the same site (an entry on another site counted, never fetched, on that trial and on every later trial of the source), and otherwise its sitemap: the one its robots.txt declares, or `/sitemap.xml` and `/sitemap_index.xml` (`src/ingest/sitemap.py:_CONVENTIONAL_PATHS`), with a few of the articles it lists. At most `trial_max_items` (5) articles per trial; an article or feed address that redirects can lead to another site, whose robots.txt is read first. **On a click only,** *Enrich source types (Wikidata)* sends the **names of sources in your list** to `www.wikidata.org`, to look each one up. **The ride-along waits for the line (R773):** it adds nothing while `world_discovery_backlog_bound` (default 2,000) or more found sites have not been checked yet (a site a trial reached that gave nothing to judge is not counted, and is checked again later), and passes over a country with `world_discovery_country_backlog_bound` (default 500) or more not checked yet; `0` removes either bound. | ethical fetcher (`guarded_session`) | `src/catalog/wikidata.py:WDQS_ENDPOINT` · `src/catalog/discover.py:_guarded_run_query` · `src/catalog/wikidata_enrich.py:_API` · `src/catalog/wikidata_apply.py` · `configs/catalog_query.yml` · `src/ingest/feed_find.py:find_trial_feed` · `src/catalog/qualification.py:trial_fetch` · `src/catalog/backlog.py:discovery_gate` |
| **Wikipedia / Wikimedia** | `*.wikipedia.org` — the per-edition Action API, one host per language edition you watch — plus `stream.wikimedia.org` (EventStreams: ONE long-lived SSE connection carrying the metadata of every edit in the editions you chose, Q108; when changes were dropped while an import paused saving, that same connection is reopened with EventStreams' own `since` to read the stretch again, row 828, never while the stream is off or airplane mode holds it; one connection carries every wiki, so a replay can re-read up to the service's whole history of all-wiki changes since that point, filtered locally: real volume on your line, and over Tor; a stretch is asked for at most 8 times that run their course (one cut short by Stop, airplane mode, a pause or a restart is asked again at a later drain while online and is not counted), with a wait that grows from 5 minutes to 6 hours after each re-read that saved nothing of it, and never while its edition's saving is failing) and `wikimedia.org` (the Analytics REST API's daily pageview top-1,000 per edition, Q706: one request per edition per day) — plus `ores.wikimedia.org` (revision-quality models) and `dumps.wikimedia.org` (full-edition dumps **and** their exact published size) — plus any alternate **mirror URL an operator adds** for the same artifact, which every shipped catalogue entry leaves empty | Ride-along on a collection pass while the Wikipedia lane is on (default on, Q702's NOTE; the top-bar toggle pauses it, and Shift+click on it stops it) — and, only on a machine where the operator ticks *Also walk every article title* in Settings → Wikipedia (off by default, Q701 = c), the `allpages` walk: every article title of each chosen edition, 50 per request, one request at a time, between the lane's drains — and, once per edition before its titles, one read of the edition's own article count (`action=query&meta=siteinfo&siprop=statistics`, asked again only after a refusal), the total Living sources shows pages seen against; nothing else reads it, so no total is read while the walk is off (R774, row 257) — on the same per-edition Action API host and the same client, so it adds no host and waits (never goes direct) when airplane mode or protected mode refuses it — and, only on a machine where the operator ticks *Also fetch the text of other changed pages* in the same place (off by default), the fetch of other changed pages: the newest text of up to 50 pages the stream reported changed but does not follow, per request, from that same host and client with the same waits — and Click: watching a page, "Refresh exact sizes", "Download" | guarded session (`following_session` for the MediaWiki and ORES APIs, `guarded_session` for the dump files: an API or a dump file, so no robots.txt read, see Transport) | `src/wiki/mediawiki.py:api_endpoint` · `src/wiki/client.py` · `src/wiki/walk.py:WikiWalker` · `src/wiki/mediawiki.py:build_walk_params` · `src/wiki/mediawiki.py:build_statistics_params` (the walk's article-count read) · `src/wiki/warm.py:WarmFetcher` · `src/wiki/mediawiki.py:build_warm_texts_params` · `src/wiki/stream.py:EVENTSTREAMS_URL` · `src/wiki/pageviews.py:PAGEVIEWS_HOST` · `src/wiki/ores.py:ORES_ENDPOINT` · `src/wiki/dumps.py:dump_url` · `src/wiki/dumps.py:DumpDownloadManager._read_url_size` (the HEAD behind *Refresh exact sizes*) |
| **Maps / OpenStreetMap** | `download.geofabrik.de` (regional extracts), `planet.openstreetmap.org` (the planet file, and the full-history planet under `/pbf/full-history/`, Q814 = b) — plus any alternate **mirror URL an operator adds**, empty in every shipped entry | Click — starting a region, planet or full-history download, reading the full-history file's exact size before it starts (one HEAD, behind the same consent), or updating a cut country with its daily change files (`<region>-updates/` on `download.geofabrik.de`: one state file and one `.osc.gz` per day owed, fetched one at a time through the guarded session whose host list is that one host; the POST refuses without `consent: true` and under the kill switch) | guarded session for the region, planet and history downloads, and for the daily files (`src/osm/replication.py:REPLICATION_HOSTS`): data files, so no robots.txt read (see Transport) | `src/geo/osm_downloads.py:GEOFABRIK_BASE` · `src/geo/osm_downloads.py:PLANET_URL` · `src/geo/osm_downloads.py:HISTORY_URL` · `src/geo/osm_regions.py` · `src/osm/replication.py` · `src/osm/update_job.py` |
| **Law** | *A class today:* the **law authorities of the jurisdictions being tracked** — **309 distinct hosts** across `configs/legal_sources.yml` (the curated portals: `eur-lex.europa.eu`, `www.legifrance.gouv.fr`, `www.legislation.gov.uk`, `www.govinfo.gov`, `www.gesetze-im-internet.de`, `laws-lois.justice.gc.ca`, `www.un.org`, `www.wipo.int`) and `configs/legal_sources_generated.yml` (national gazettes and attorney-general chambers). Each file has two halves: its `documents:` are polled by the law tracker, least-recently-checked first, and only the ones you watch; its `sources:` are seeded into the source directory and crawled like any press source. | **Ride-along, default on.** Switch it off with `auto_track_law` (Settings → Advanced → Collection, or `PUT /api/scheduler/config`); `src/scheduler/runner.py:_lane_pending_kinds` reads it, and it also stops the AI change summaries that follow the check. | ethical fetcher | `src/law/track.py:auto_track_due` · `src/scheduler/runner.py:_lane_pending_kinds` · `src/law/catalog.py` |
| **Official statistics** | `api.worldbank.org`, `ec.europa.eu` (Eurostat), `ourworldindata.org`, and any JSON-stat / PxWeb URL **you** paste in (e.g. IRENA) | Click ("Load standard country data", a figure's fetch) **and a ride-along, default on**: `country_data_per_pass` defaults to **2** and bootstraps the first load of a curated indicator in the background; set it to `0` to stop it. **And a second ride-along, default on:** every TRACKED figure re-fetches from its publisher on the markets lane while `auto_refresh_stat_subscriptions` is on (*Refresh the statistics I subscribed to on every pass*; **on by default** — the maintainer's ruling R31 of 2026-09-25, which restores ruling #12's scheduled vintage refresh; before Q1020 retired the scheduler `mode`, it ran only in the markets mode). Tracked means every figure you fetched AND every standard indicator the ride-along above loaded, because both record a subscription. Each re-fetches at most once per its own interval (30 days unless you change it), at most 50 per pass, never in airplane mode; untick the box, or disable a figure under Governments → Statistics, to stop it. The consent popup lists this row as on while EITHER switch is on. **Transport hardening (R584):** each of the four fetchers reads its body under a bound derived from the request's own shape (World Bank from `per_page`, Eurostat from its documented 50,000-values-per-query limit [provisional, not verified live], the OWID grapher from areas × years, JSON-stat from a `max_cells` argument) and stops reading when it passes it; the World Bank, Eurostat and OWID grapher sessions may reach only their own host AND directory (`/v2/`, `/eurostat/api/dissemination/statistics/1.0/data/`, `/grapher/`), so a redirect elsewhere is refused before it is sent. The JSON-stat fetch has no host or directory list because the URL is yours, so only its body is bounded. Named limit: the timeout bounds each read, not the whole transfer. | guarded session (published APIs, so no robots.txt read: see Transport) | `src/stats/fetch.py:WORLDBANK_API_BASE` · `src/stats/fetch.py:EUROSTAT_API_BASE` · `src/stats/fetch.py:OWID_GRAPHER_BASE` · `src/api/governments.py:advance_country_data` · `src/scheduler/runner.py:_lane_step_country_data` · `src/scheduler/runner.py:_lane_step_markets` |
| **Markets & commodities** | `fred.stlouisfed.org`, `www.eia.gov`, `www.imf.org`, `www.worldbank.org` — the bundled commodity and index feed catalogs | **Ride-along, always on** — the markets rung runs on every online pass (a feed fresher than its threshold is skipped). Its budget has no toggle. **Plus the page each of *your own* price-extraction rules names**, fetched on the same lane **only while `auto_run_market_rules` is on** (*Run my price-extraction rules on every pass*; off by default — before Q1020 those rules ran only in the retired markets mode, and an install that was in it is migrated to on). | ethical fetcher | `src/markets/pipeline.py:import_due_feeds` · `src/markets/feed_catalog.py` · `configs/commodity_feeds.yml` · `configs/index_feeds.yml` |
| **Calendars** | The bundled directory `configs/calendar_feeds.yml`: `date.nager.at`, `www.openholidaysapi.org`, `www.officeholidays.com`, `www.calendarlabs.com`, `www.hebcal.com`, `litcal.johnromanodorazio.com`, `worldpublicholiday.com`, `fosdem.org`, `f1calendar.com`, `www.matchesio.com`, `www.rocketlaunch.live`, `pirate.monkeyness.com`, `raw.githubusercontent.com`, `jonamarkin.github.io` — plus any `.ics` URL **you** add. (Four more hosts ship in that file and are **never fetched**; they are named under the table.) | **Ride-along, default on.** Switch it off with `auto_import_calendars` (Settings → Advanced → Collection, or `PUT /api/scheduler/config`). Up to five feeds per pass also have their robots verdict re-verified. | ethical fetcher | `src/events/feeds.py:CATALOG_PATH` · `src/events/feeds.py:_DEAD_DEFAULT_HOSTS` · `src/scheduler/runner.py:_lane_step_calendar` · `src/monitoring/feed_preflight.py:_feed_targets` |
| **Hazard feeds** | `earthquake.usgs.gov`, `www.gdacs.org` | **Ride-along, default on.** Switch it off with `auto_track_signals` (Settings → Advanced → Collection, or `PUT /api/scheduler/config`). Until 2026-09-30 that route answered 200 and changed nothing, because the request model did not declare the key; it is declared now and pinned by `tests/test_security_endpoint_enumeration.py`. | ethical fetcher | `src/api/hazards.py:_FEEDS` · `src/scheduler/runner.py:_lane_step_hazards` |
| **Keyword translations** | `www.wikidata.org` (the Action API: `wbsearchentities` to find one concept's item, then `wbgetentities` for that item's labels and aliases in the app's twelve languages) | Click — *Settings → Advanced → Keyword translations → Load*. Nothing schedules it and no pass rides along; **one request per 10 seconds** (R8), and the load refuses under airplane mode with a refusal that names the kill switch. The rings it writes land in this install's own ring file at the LOWEST precedence, so a hand-curated ring still wins. | ethical fetcher (`guarded_session`) | `src/analytics/wikidata_rings.py:API_ENDPOINT` · `src/analytics/ring_loader.py` · `src/api/insights.py` (`/api/insights/ring-load`) |
| **Places and people** | `www.wikidata.org` (the Action API: `wbgetentities`, up to 50 items a request, for the labels and descriptions in the app's twelve languages and four claims — P31, P17, P625, P571 — of the Wikidata items the corpus mentions) | Click — *Settings → Advanced → Keywords → Places and people → Fetch from Wikidata*. Nothing schedules it and no pass rides along; **one request per 10 seconds** (R8); the fetch refuses under airplane mode with a refusal that names the kill switch, before the first request and between requests. The items are cached in this install's own database and ride a backup restore (R71, Q823 = a): an item the corpus lacks is added, and one it already holds with other values keeps its own while the backup's values wait beside it for you to keep or discard. | ethical fetcher (`guarded_session`) | `src/entities/wikidata_items.py` · `src/entities/items.py` · `src/api/entities.py` (`/api/entities/items/fetch`) |
| **Climate series** | `data.giss.nasa.gov` (NASA GISS GISTEMP v4 table CSVs: global, northern and southern hemisphere temperature anomalies; DATA purpose: three small CSV files, never an article); `www.cpc.ncep.noaa.gov` (NOAA Climate Prediction Center: the Oceanic Niño Index, one small ASCII table of three-month Niño 3.4 sea-surface-temperature anomalies, DATA purpose; the fetcher's session may reach only that host AND only `/data/indices/`; the table shape is documented, not yet verified against a live download); `earthquake.usgs.gov` (the FDSN event service: a plain-integer `count`, then a `query?format=csv` of earthquakes at or above a stated magnitude for a window of whole months; DATA purpose, two requests per click; separate from the **Hazard feeds** ride-along relay); `raw.githubusercontent.com` (the requests are for the `owid` organisation's `co2-data` and `energy-data` repositories only: Our World in Data's two bulk climate CSVs, DATA purpose, tens of megabytes each; the host serves any repository, so the path is fixed in code and the OWID fetcher's session may reach only its own host AND only the two directories `/owid/co2-data/` and `/owid/energy-data/`: a redirect to another host or another directory is refused before it is sent, and a path carrying a dot segment, a `%` escape or a backslash is refused rather than normalised; the requested URLs are only the two fixed ones, `/owid/co2-data/master/owid-co2-data.csv` and `/owid/energy-data/master/owid-energy-data.csv`, with no URL from configuration or user input); `www.ncei.noaa.gov` (NOAA NCEI GHCN-Daily: one fixed-width `.dly` file per weather station, named by its station id, which is validated before it can reach the URL; DATA purpose, never an article; the session is held to the `/pub/data/ghcn/daily/ghcnd-all/` directory); `noaadata.apps.nsidc.org` (NSIDC Sea Ice Index v3, G02135: the daily extent CSV for each hemisphere, two small files; DATA purpose, never an article; the session may reach only its own host AND only `/NOAA/G02135/`; the NSIDC file shape is likewise documented, not verified live, and NSIDC replaces its near-real-time tail with the final product, so each fetch is its own vintage) | Click only (the Climate tab's Fetch / Update button, one dataset per click; `POST /api/climate/fetch` refuses on its own without `consent: true`, and refuses a malformed GHCN station id with a 422 before anything is sent) — nothing schedules it and no pass rides along; the button passes the one consent popup, and the fetch refuses under airplane mode before any request, with a refusal that names the kill switch. It runs one at a time as a background job. Each fetch is stamped as its own vintage (GISTEMP is retro-revised) and stores only the values that are new or that the publisher revised (R662), with a fetch record of its own; reading the tab afterwards makes no request. The table shape is documented, not yet verified against a live download. Each climate fetcher reads its body under a bound derived from its table's shape and stops reading when it passes it (named limit: the timeout bounds each read, not the whole transfer), and reads the kill switch between chunks, so Stop ends a download already under way. The earthquake fetch asks the service's own count first, so a window over its 20,000-event maximum is refused rather than truncated; its CSV shape is likewise documented, not verified live, and so is the OWID table shape. The GHCN-Daily fetcher follows the same terms: days that failed NCEI's quality checks are shown as gaps, never as measurements, and its file layout is documented, not yet verified against a live download. | ethical fetcher (`guarded_session`) | `src/stats/fetch.py:GISTEMP_BASE` · `src/stats/fetch.py:fetch_gistemp` · `src/stats/fetch.py:USGS_QUAKES_BASE` · `src/stats/fetch.py:fetch_usgs_quakes` · `src/stats/fetch.py:OWID_BULK_BASE` · `src/stats/fetch.py:fetch_owid_dataset` · `src/stats/fetch.py:NSIDC_BASE` · `src/stats/fetch.py:fetch_nsidc` · `src/stats/fetch.py:GHCND_BASE` · `src/stats/fetch.py:fetch_ghcnd_station` · `src/stats/fetch.py:ONI_URL` · `src/stats/fetch.py:fetch_oni` · `src/api/climate.py` · `src/stats/climate.py:run_fetch` |
| **IPCC reports** | `www.ipcc.ch` (the four AR6 Summaries for Policymakers as PDFs: WGI, WGII, WGIII and the Synthesis Report; DATA purpose, four documents, each stored as one Article under its own "IPCC reports" source; the press RSS is a separate, scheduled source) | Click only (Advanced → Statistics producers → IPCC reports; `POST /api/ipcc/spm/{key}/fetch` refuses on its own without `consent: true`) — nothing schedules it and no pass rides along; the fetch refuses under airplane mode before any request, with a refusal that names the kill switch, and runs one at a time as a background job. A body that is not a PDF, is truncated or yields no real prose stores nothing. IPCC copyright, reuse with attribution; exact terms to be confirmed by the operator. The PDF URLs are documented, not yet verified against a live download. | guarded session held to `www.ipcc.ch`, after a robots.txt read through the ethical fetcher (documents on a website, not an API: a robots.txt that disallows the report or cannot be read refuses the fetch, fail closed) | `src/ingest/ipcc_spm.py:SPM_CATALOG` · `src/ingest/ipcc_spm.py:fetch_spm` · `src/api/ipcc.py` |
| **Medical papers (PubMed)** | `ftp.ncbi.nlm.nih.gov` (NLM's PubMed update files under `/pubmed/updatefiles/` only: the directory listing, each update file and its `.md5` checksum; DATA purpose, bulk files NLM publishes for download) | Click only (Advanced → Medical papers; `POST /api/medical/fetch` refuses on its own without `consent: true`) — nothing schedules it and no pass rides along; it refuses under airplane mode before any request with a refusal that names the kill switch, and Stop ends a download under way between chunks. Each file is read whole in memory under a byte cap and a decompressed-size cap, checked against NLM's `.md5`, and only the records whose PMID, DOI or PMCID the corpus cites are kept (R745; the store also honours a list of ids a user names, but no route or control fills it yet, R759); the rest is discarded and the file is never written to disk. The corpus-cited ids come from a read-only scan of stored outbound links: no id is ever sent to NCBI. Update files carry only recently revised papers, so most cited papers are not found yet, and the panel shows that count (R750). NLM data, public domain in the US; abstracts may carry publisher copyright, kept with the record. | guarded session held to `ftp.ncbi.nlm.nih.gov` and the `/pubmed/updatefiles/` directory; no robots.txt read (DATA files published for bulk download, the climate datasets' posture); every file name comes from the listing and must match NLM's own pattern | `src/medical/fetch.py:UPDATE_BASE` · `src/medical/fetch.py:run_fetch` · `src/api/medical.py` |
| **Medical papers: retraction check (Crossref)** | `api.crossref.org` (`/v1/works/<DOI>` only: one request per DOI of a paper medical.db already keeps; a published API, so no robots.txt read) | Click only (Advanced → Medical papers, "Check retractions with Crossref"; `POST /api/medical/crossref` refuses on its own without `consent: true`) — nothing schedules it; it refuses under airplane mode before any request with a refusal that names the kill switch, and airplane mode or a transport change ends a run under way between two requests, named (R768/R772). **What leaves:** the DOIs of the kept papers, which show which papers your corpus cites; the consent text says so before the click. No key (the API needs none), no `mailto`, no name or contact detail: the User-Agent is the generic `OpenOmniscience`, and in protected mode the generic browser agent (R657). No PMID, title or corpus text is sent. Crossref also sees this computer's address and the time of each request, and the consent text says that too; when the app is already online, the same words are asked as a plain confirmation (R683's pattern). At most 1,000 DOIs a click (200 by default), never-checked first, about four requests a second, one at a time (under Crossref's public-pool limit of five); a 429 or 503 ends the run named, three requests in a row with no answer end it, and the DOIs not yet asked are not charged. A DOI holding a dot segment (`.`, `..`, `..;x`) is never sent, since a client or server could resolve it to another work. What Crossref lists (a retraction, withdrawal, correction or expression of concern, with its source — the publisher or Retraction Watch — and date) is stored in medical.db beside the PubMed record, never over it; a paper never asked reads as not checked, never as not retracted, and an answer with no notice is shown with its date as what Crossref holds, not proof the paper stands (R1004, row 1002). Crossref metadata is published as open data; the Retraction Watch records' terms are re-read on the operator's networked check. | guarded session held to `api.crossref.org` and the `/v1/works/` directory; a DOI that cannot be sent as a plain path is skipped and counted, never encoded or guessed | `src/medical/crossref.py:WORKS_BASE` · `src/medical/crossref.py:run_check` · `src/api/medical.py:medical_crossref` |
| **Conflict events (UCDP)** | `ucdp.uu.se` only (`/downloads/ged/` and `/downloads/candidateged/`: the ONE fixed release file per dataset written in this app version, ged261-csv.zip for GED 26.1 and GEDEvent_v26_0_10.csv for Candidate 26.0.10; DATA purpose, files UCDP publishes for download; its robots.txt is read first and fails closed) | Click only (Settings → Advanced → Conflict events, "Fetch GED" / "Fetch Candidate (preliminary)"; `POST /api/conflict/fetch` refuses on its own without `consent: true`) — nothing schedules it; it refuses under airplane mode before any request with a refusal that names the kill switch, and airplane mode ends a download under way; Stop on the job ends the load once the file has arrived, before anything is stored, and, while it is read, every 10,000 rows read and between batches written. **What leaves:** one robots.txt read and one GET of a public file; nothing from the library, no key, no name and no contact detail (the app's bot User-Agent, the generic browser agent in protected mode, R657). UCDP sees this computer's address and the time, and the consent text says so with the host and the approximate size (about 39 MB for GED, 2 MB for Candidate). No directory listing is read and no file name is guessed: a missing file (404), an error, a redirect (none is followed, even to another address on the same host), an HTML or other wrong content type, a file of another version or an unexpected header is refused by name and nothing falls back to another address. UCDP's API host `ucdpapi.pcr.uu.se` now asks for an access token, so it is never contacted (V1-2). **The offline path:** `POST /api/conflict/import` reads a release file the person downloaded themselves, through the same size, ZIP and header checks, and sends nothing, so it works in airplane mode. The rows go into the library (`conflict_events`, `conflict_datasets`); a newer release replaces an older one only once it is fully read, so a failed or stopped load leaves the release held before intact, and an older release never replaces a newer one; a restore carries a dataset's release only where none is held, and only a release whose version has its dataset's own UCDP shape and a year no later than this one, and only rows within the bounds a load writes (each value of its type and range, real dates, coordinates in range, no negative toll, text within the load's cuts and without NUL; the rest is counted and named in the report), with each event's country code derived again from UCDP's number and date and its licence line rewritten from the release (the coordinator's 2026-12-18 ruling, row 1149). **Removal (row 1152, R1098):** `POST /api/conflict/remove` removes a held release only on the person's click and `confirm: true`, naming the version and event count the confirm showed (one guarded DELETE of the pointer; a release that moved since is left alone); its rows follow in batches, each of which stops if a release is held again; rows a stopped removal left are counted in the status and cleared by the person's confirmed click, or by the next load of that dataset or a restore that carries in a release of it, either started by the person; the removal sends nothing and nothing calls it in the background. A fetch or import replaces a held release only if it is still the one the person's consent or confirm named (version and event count, sent with the request, checked before anything is written and again by the compare-and-swap that makes the new release live); otherwise nothing is replaced and the app says so, and the person can look again and confirm again. A load or a removal does not start while a restore is being applied (the restore's start hold). Licence: CC BY 4.0, kept with the rows. | guarded session held to `ucdp.uu.se` and its two download directories; a redirect to any other host is refused before it is sent; the body is read to at most 128 MiB, a ZIP lists at most 4 entries in a directory of at most 64 KiB, no ZIP64 (read from its end record before its directory is built), and holds exactly one CSV named like a UCDP release with a release year no later than this year (the same name and year rule for a bare CSV), unencrypted and compressed only by store or deflate, at most 768 MiB uncompressed and at most 60 times its compressed size; a damaged member is refused by name; no line may pass 1 MiB and no CSV record (as csv itself reads it, quoted line breaks included) 1,048,576 characters and no release 3 million events | `src/conflict/fetch.py:RELEASES` · `src/conflict/fetch.py:download` · `src/conflict/files.py:check_release` · `src/api/conflict.py:conflict_fetch` · `src/api/conflict.py:conflict_import` |
| **Weather** | `archive-api.open-meteo.com` | Click — "Fetch weather context" on a corroboration Lead or a Claim Workspace offer (R683), and Climate → Your place (R675). Both `POST /api/weather/context` and `POST /api/weather/anomaly` require `consent: true` and answer 409 under the kill switch; a slice already held is answered locally with neither. Every request asks first, naming the rounded place and the host (the consent popup when offline, a confirmation when already online). The place is rounded to 0.1° (`round_place`, the page's arithmetic exactly) before it is sent or kept; every slice is kept in the encrypted `app_state` table, never a loose file, and the plaintext `weather_context/` folder older versions wrote is deleted at startup. Failure sentences, the activity readout and logs drop the query string (`PRIVATE_QUERY_HOSTS`); re-viewing (`GET /api/weather/anomaly/held`, `GET /api/weather/context/held`) sends nothing and asks nothing, and the page reads it before it asks. The person's own place is kept under its own key prefix, never found by a corroboration offer or carried in a claim bundle, and a panic wipe also clears the rounded place the browser kept. CC BY 4.0, disclosed at the point of use. | ethical fetcher | `src/weather/openmeteo.py:ARCHIVE_BASE` · `src/weather/openmeteo.py:round_place` · `src/weather/held.py` · `src/ingest/fetch_verdict.py:PRIVATE_QUERY_HOSTS` |
| **Discover by topic** | `html.duckduckgo.com` for the search — the only host the search session may reach; the redirector DuckDuckGo wraps its results in is unwrapped locally and never followed (see under the table). **Then each site the search returns** (20 distinct domains by default, `max_sources`, and never more than the 50 results the search asks for), which no list can name in advance: on each, `/robots.txt`, the result page, every feed link that page names (which may sit on another site, whose `/robots.txt` is read too) and these 19 feed addresses (`FEED_PROBE_PATHS`): `/rss` `/rss.xml` `/rss2.xml` `/rss2.0.xml` `/feed` `/feed.xml` `/atom.xml` `/rdf.xml` `/news/rss` `/rss/news` `/rss/feed` `/feed/rss` `/index.rss` `/index.xml` `/index.atom` `/blog/rss` `/blog/feed` `/posts/rss` `/articles/rss`; each feed found is fetched again to check it is a feed. **Any of these addresses that redirects** (up to five hops, `_MAX_REDIRECTS`) leads to that other site as well, whose `/robots.txt` is read first. The consent popup's hover names the same addresses, and `tests/test_topic_discovery_disclosure_r761.py` ties the two lists and the fetch set together (R761) | **Opt-in, off by default** — the endpoint refuses with an honest message until you enable *Settings → Advanced → Safety → External topic discovery* (`OO_DISCOVERY_EXTERNAL=1` headless). Strictly user-triggered: never part of ingestion, the scheduler, or any default path. | The search: a guarded session held to `html.duckduckgo.com`, after a robots.txt read through the ethical fetcher (the search page is a page, not an API: a robots.txt that disallows it, for the app's agent or for the agent the search sends, or cannot be read, refuses the search, and the endpoint answers `refused_by_robots` with the reason; nothing works around it). The result sites: the ethical fetcher (robots.txt fail closed per site, the SSRF guard, per-host politeness); a refused or failed site yields no feed | `src/services/duckduckgo.py:DuckDuckGoSearch.BASE_URL` · `src/services/duckduckgo.py:DuckDuckGoSearch._unwrap_search_redirect` (the refusal) · `src/services/duckduckgo.py:DuckDuckGoSearch.discover_rss_feeds` · `src/services/duckduckgo.py:FEED_PROBE_PATHS` |
| **Local AI install & weights** | `api.github.com` (the official Ollama installer and its attested `sha256`); `github.com`, the host of the installer's download URL that API response names (`browser_download_url`) — a value read from the response, not a URL we build — which redirects to GitHub's release-asset storage: `release-assets.githubusercontent.com` when measured on 2026-09-27, `objects.githubusercontent.com` before GitHub moved it; `ollama.com`, from which the verified install script then downloads the Ollama program itself; `huggingface.co` (vLLM model weights), `pypi.org` (installing vLLM into the managed venv) — plus whatever registry **Ollama's own daemon** contacts for a model pull (see Transport) | Click, through the **separate AI-egress consent window** — a third state in which the kill switch stays engaged, the collector stays stopped, and only the install is exempted. An install step started while that window was open may finish past the window's deadline (row 1026, R1050): no deadline ends it, only a stop does (closing the window, Stop, going offline, airplane mode, the kill switch, switching protected mode on, settings that can no longer be read, or the app exiting), and a stop ends the child processes the app started (a model pull runs in Ollama's own daemon, which is not a child of this app); from the first check after the deadline (every few seconds) the window status and the network indicator say it is still downloading, with Stop beside it, and the egress log records each run that check sees past the deadline with its start and end; no new install step or request is allowed past the deadline. Going offline stops a running install child the same way a transport change does, and the app ends the install children it started when it exits. Its dialog, which says these downloads do not go through your proxy, is shown before every install step, online or not (the *Set up local AI* chain asks once for all its steps). While protected mode is chosen (or the settings cannot be read) the spawned steps below are refused before they start (409, named; R763; switching protected mode on also stops a step already running and says so, R765, as settings that can no longer be read do, R769), as the app update's are, because they would drop the proxy; the server does not refuse the installer check, which goes through the proxy; the dialog refuses it too when it can read the mode first | **Mixed.** The installer check is two guarded fetches: the release lookup on `api.github.com`, whose session is held to that one host (`GITHUB_API_HOSTS`: a redirect off it is refused, not followed, and the 502 says so without naming where it pointed), then the release asset it names, whose session is held to `GITHUB_ASSET_HOSTS` (`github.com`, `release-assets.githubusercontent.com`, `objects.githubusercontent.com`: the address the release names and each redirect hop must be on that list, so a redirect or an address off it is refused, not followed, and answers 502 with a fixed sentence that names no host; any other failure of either fetch, including a `Location` on a followed hop that `requests` cannot read (the address the release names is checked first and an unreadable one is a refusal), answers 502 with its own fixed sentence and only `HTTP <status>` or the exception's class name, R142: the signed storage address that a failed download would quote never reaches the response, the UI or this app's log, and the HTTP library's own log lines carry neither path nor query (`src/ingest/urllib3_log.py`, see the fixed-endpoint paragraph below for what that does not cover)) and verified against GitHub's attested `sha256` (`src/llm/installer.py:resolve_and_verify`). **The storage host is GitHub's to choose and has moved once**, and the list was set from this repository's own record rather than a fresh look at the live redirect (the build sandbox cannot reach it), so when GitHub moves it again the download is refused and the install says to use `ollama.com/download` until the list is updated (the registry entry `github-release-asset-hosts` dates it); what comes back is also checked byte for byte against the attested `sha256`, so a different script is refused whichever host served it. `huggingface.co` (for the weights) and `pypi.org` are reached by a **spawned process** — `huggingface_hub` and `pip`/`uv` — over **clearnet, not through this app's fetcher or proxy**; the one in-app read of `huggingface.co` is the release run's, described under the table. `ollama.com` is also the spawned process's: running the verified, staged script (`src/llm/installer.py:run_installer`) hands the rest of the install to **Ollama's own script**, which downloads the Ollama program with `curl` over clearnet (maintainer Q9) and, on a machine with an NVIDIA GPU but no driver, fetches that driver from NVIDIA's package repository and the distribution's own mirrors. We verify the script's bytes, not what it then fetches; its reach is Ollama's to change. A model pull is a loopback `POST /api/pull` to the Ollama daemon, which then egresses on its own: this app neither builds that URL nor can name the host, and saying so is more honest than guessing one. **Model text stays on the machine only as far as the app can see (R671, R688):** an Ollama cloud model (a `:cloud`/`-cloud` name, or a local alias whose `/api/tags` entry carries a remote field) is refused for generation, pull, unload and queueing, because the daemon forwards it to ollama.com from its own process, beyond the socket guard. The vLLM address refuses an Ollama daemon carrying such a model and a server whose `/v1/models` cards name a proxy owner (`openai`, `litellm`). Any other local OpenAI-compatible server (llama.cpp, LM Studio) receives text, and Settings › Models says the app cannot see where that server sends it. Not seen: a loopback relay that passes the real answers through (`ssh -L`, nginx, socat, a router in front of remote workers), a server that misreports `owned_by`, and a different server taking the port between the check and the request (`src/llm/vllm_client.py:VllmClient._require_local_server`). Every `ollama.com` literal in our source is a **page we link you to**; the one fetch of that host is the install script's, never this app's. Disclosed at the consent step, and in the consent popup's hover for this lane. A model download from Hugging Face carries the Hugging Face sign-in token found on the machine, if there is one. | `src/llm/installer.py:GITHUB_LATEST_RELEASE` · `src/llm/installer.py:GITHUB_API_HOSTS` · `src/llm/installer.py:GITHUB_ASSET_HOSTS` · `src/llm/ollama.py:OllamaClient.pull` (the loopback `POST /api/pull` that asks the daemon to fetch) · `src/llm/vllm_lifecycle.py:_SNAPSHOT_SCRIPT` · `src/llm/vllm_lifecycle.py:_resolver_argv` · `src/llm/weights_pin.py` |
| **App updates** | `api.github.com` (the tags list, and, only when the newest release has the same version number as this install and git does not show that the install holds it, that release commit's date, asked by its public commit id. The commit this install runs is never sent, but asking for that date shows GitHub that this install has that version number, in protected mode too; as with the tags list, the User-Agent names the app and its version, or is the generic one in protected mode; an update is a published `vX.Y.Z` release tag or nothing, and with no tag the check says no release exists to update to, R760); `github.com` (the `git fetch` of the checked version from this repository). Nothing else: no package is ever downloaded | Click only: **Check for update** and **Update and restart** each go through the one consent popup, and the update is a second, separate confirm; the server refuses the update (409, named) while airplane mode is on or protected mode is chosen; never automatic | **Mixed.** The check is made of guarded fetches on `api.github.com` (the tags list, page by page, then at most one read of the release commit, row 1384), each session held to that one host (a redirect off it is refused, not followed; the answer names no address), gated by the kill switch like every in-process fetch. When that date cannot be read, the page says it cannot tell, never "up to date". These dates are the committers' own word, and for a release tagged off `main` a shallow install made after it reads as up to date. The local git reads may use no network protocol, so a partial clone cannot fetch by itself. The install itself is a **spawned process**: after the app has stopped cleanly (database and WAL closed through the ordinary shutdown) `scripts/apply_update.py` runs `git fetch` over clearnet, **not through this app's fetcher or proxy** and out of reach of the in-process socket guard, which is why the gate sits before anything stops: the server refuses the apply while the kill switch is on (the spawned process would otherwise egress while the app shows offline) and in protected mode (it would otherwise drop the proxy, a deanonymisation), and this lane's hover in the consent popup says so. The helper and every child it starts (git, pip, the launcher) run without the passphrase variables, so the restarted app opens locked. It refuses any plan whose ref is not a `vX.Y.Z` release tag (the server's apply and its spawn refuse one first), and unless the configured `origin` URL names this repository, the tree is clean and on `main`, and the fetched commit equals the commit the check read; a version that changes the dependencies (`requirements.lock`, or the dependency lists, extras, `requires-python` or build system in `pyproject.toml`) is **refused before anything is swapped** and left to the installer, because installs resolve packages differently; otherwise the swap is `git merge --ff-only` and the version metadata is refreshed with `pip install --no-index --no-deps --no-build-isolation -e .` (no network; skipped without a local setuptools). Before swapping, the helper refuses when the app's port already answers (it was started again by hand or by a supervisor). After the restart it watches the launcher: when it exits before the app ever answers on its port, the checkout is put back and the old version started again (on Windows the launcher is started so its window ends with the server, and a window the person closed is their stop, never undone); a new version whose database code changed (`migrations/versions/` or `src/database/`) and fails may already have altered the store at start-up (tables, FTS triggers, self-heals), so the old code can start on it: that rollback is recorded as such and Settings says to restore the last backup or re-run the installer if the app misbehaves. A rollback (or a reset after a failed merge) runs only while the checkout is still exactly as the helper left it (that commit, on `main`, clean), so an edit or branch switch made meanwhile is never discarded; on Windows a lock left by a merge killed on timeout is not removed (the real git may still hold it), and the result says the restore is incomplete. A helper that fails unexpectedly still starts the app again. One update at a time: the server refuses a second apply and the helper holds a lock file. Release tags are **not** signature-verified (no signing key is published); this is "the commit GitHub named is the commit fetched", not more: the origin pin is on the configured `remote.origin.url` string (a git `insteadOf` rewrite in the user's own git config can still point the fetch elsewhere), so what binds the code is the commit check. An install that is not such a checkout is shown the manual steps instead. | `src/maintenance/self_update.py:TAGS_URL` · `src/maintenance/self_update.py:COMMIT_URL` · `src/maintenance/self_update.py:GITHUB_API_HOSTS` · `scripts/apply_update.py:ORIGIN_OK` |
| **Newsletter mailbox** | The **mail server you configure** (IMAP/POP3) | Click — only when you trigger a pull | **Not the ethical fetcher:** raw `imaplib`/`poplib` (mail protocols have no robots.txt or HTML to parse). Its own explicit kill-switch check refuses while offline is engaged, and a pull already running reads the switch again before every command and every message: a Stop ends it, closes its connection without a further command (at most the one already past its switch read goes out), and keeps what it had fetched (R640); the Stop also shuts the live socket down, so a pull blocked on a stalled server ends at once, even one that never answers the TCP connect (R652). The one step a Stop cannot cut is a name lookup already in progress before that connect: it runs in the C library until the system resolver answers or times out, and only then does the pull read the switch and end, without connecting; while airplane mode's socket guard is in place, a lookup that starts after the Stop is refused outright (R639). Each read or write gives up after 60 s (R647). Over TLS the server's certificate chain and name are checked against this computer's trust store (`ssl.create_default_context()`; the libraries' own default checks neither); a failed check refuses the pull before any command or password is sent (only the TLS handshake has gone out), naming the cause, with no fallback and no switch that turns the check off (R650). With `use_ssl=false` (an API-only option: the app's own form always speaks TLS from the first byte) the pull upgrades with STARTTLS (IMAP) or STLS (POP3) before any credential, with the same checked context; only the capability request, the upgrade request and, after a refusal, a LOGOUT/QUIT go out in plaintext. A server that does not offer the upgrade, refuses it, greets as already logged in (PREAUTH), or fails the check is refused the same way, so a mailbox password is never sent unencrypted (R651). A timeout or a dropped connection during either handshake is refused as a TLS failure too, and nothing the server said in plaintext is kept past the upgrade. A server's own error reply (its greeting, its capability list, a refused login, a failed command) ends the pull in fixed words naming the server, the port and the step, and is never quoted, since before the upgrade anyone on the path can write it (R653). | `src/ingest/email.py` · `POST /api/newsletters/mailbox` |
| **Chain of custody** | `a.pool.opentimestamps.org`, `b.pool.opentimestamps.org`, `alice.btc.calendar.opentimestamps.org` | **Opt-in, off by default** — the "opentimestamps" anchoring mode. All three reachable paths are consent-gated (invariant #14f): the "Anchor root" button, the endpoint itself (`consent: true`), and turning the setting on (`ots_consent: true`, demanded once on the local→OTS transition, never re-stamped on every save). | **Not the ethical fetcher:** the OpenTimestamps client library's own HTTP calls. `ots_stamp()` refuses **by name** when the kill switch is on. | `src/custody/timestamp.py:DEFAULT_CALENDARS` |

  **Not a lane of the app: the place gazetteer build is an operator's command, so it is not in the table above (and not in the
  consent popup's hover, which lists only what the app itself can do).** `scripts/build_place_gazetteer.py` reaches `www.wikidata.org` (the Action API: `wbgetentities`, up to 50 items a request, for population (P1082), labels in the app's twelve languages and a coordinate check of the OpenStreetMap `place=*` objects of a country the operator ingested). **An operator's command, never the app** — `python scripts/build_place_gazetteer.py --country CC --online`; the flag is the consent, and nothing schedules it. It goes out on the operator's own transport (Tor or a proxy per `OO_FETCH_MODE` / `OO_HTTP_PROXY` or the data directory's persisted settings) and **refuses unless that transport is named there or the operator passes `--clearnet`** — a fresh or throwaway store holds none of their settings, and a silent clearnet default would be a downgrade. **One request at a time, one request per 10 seconds** (R8: it protects Wikidata's shared servers and the standing of this User-Agent), each carrying `maxlag` and a descriptive User-Agent, `Retry-After` honoured, and the pace gate waited on before every request, retries included. The script is its OWN process: it checks its own kill switch (before every request, by name), which only that process can engage, so it cannot see the airplane state of a running app — run it with the app stopped; the flag is the consent. A refusal by the transport or the kill switch stops the run with a named reason, and it writes nothing if any QID was refused or the run was interrupted. `--plan` counts the QIDs and the minimum run time and makes no request. The output is a repository file (`configs/places_gazetteer.yml`), not a cache in the user's database. Fetcher: ethical fetcher (`guarded_session`). Code: `src/entities/gazetteer_build.py` · `scripts/build_place_gazetteer.py`.

  **Not a lane of the app either: the topic thesaurus build (R737) is an operator's command, and it is offline unless told
  otherwise.** `scripts/thesaurus_build.py --source FILE` builds a SKOS thesaurus (EuroVoc first) from a file the operator
  downloaded and opens no connection (a test patches the socket layer to prove it). Only `--fetch-url URL --online` downloads, and
  only from the publisher's hosts (EuroVoc: `op.europa.eu`, `publications.europa.eu`): the URL the operator copied is checked as a
  whole (https, port 443, no user name, both URL readings) before anything goes out; the publisher's robots.txt is read first
  through the ethical fetcher (held to the same hosts) and the download is refused when it disallows the address or cannot be
  read (fail closed; asked again for a redirect that lands on another address); every redirect hop is held to the same two
  hosts by the guarded session (`guarded_session(allowed_hosts=...)`, which also honours the kill switch and the operator's
  transport), the final address is checked again, and the body is streamed to disk under a size cap. Like the gazetteer build it
  refuses an unnamed transport unless the operator says `--clearnet`, and runs in its own process, so `--online` is this run's
  consent. The result lands in `<data dir>/thesauri/`; the app reads it only when its format and SHA-256 match its build summary
  (`src/catalog/thesaurus_store.py`), and the summary the operator sends back holds counts and hashes, no label and no path.
  Code: `scripts/thesaurus_build.py` · `src/catalog/thesaurus_store.py`.

  **Not a lane of the app: maintainer build scripts reach the network directly (row 129).** These scripts run in their own
  process with raw `urllib.request` or `requests`, so none of the app's guards apply to them: no kill switch (it is installed on
  app boot only), no socket guard, no robots.txt read, and the maintainer's own transport with no Tor or proxy setting read.
  None is run or scheduled by the app. These are maintainer builds whose output is a file committed to this repository after
  review: `scripts/enrich_sources_wikidata.py`, `scripts/generate_wikidata_rings.py` (both
  `www.wikidata.org`, the Action API), `scripts/generate_wikidata_elections.py` (one SPARQL request to `query.wikidata.org`),
  `scripts/build_country_polygons.py`, `scripts/build_disputed_areas.py`, `scripts/build_world_outline.py` (Natural Earth
  GeoJSON from `raw.githubusercontent.com`), `scripts/build_ip_geo.py` (the DB-IP country table from `download.db-ip.com`, with
  `raw.githubusercontent.com` as its mirror). `scripts/build_world_news_catalog.py` (`query.wikidata.org`, SPARQL) writes
  `configs/world_news_sources.yml`, which is not committed; when that file exists the app seeds its sources beside the curated
  catalogue (`src/ingest/seed_sources.py`, provenance `wikidata`; seeding registers sources and fetches nothing). **One is pointed at users:** `scripts/build_city_gazetteer.py` (`query.wikidata.org`, one SPARQL request) writes `configs/cities.yml`, which is not committed (only `configs/cities.sample.yml` ships) and which the app reads in preference to the sample; the Map's empty state and the user manual tell the user to run it. Since row 132 it goes the way `scripts/build_place_gazetteer.py` does: it prints the host and the transport first, refuses a `refused` or `unknown` transport, sends nothing without `--online`, refuses a direct transport that nothing in the data folder or the environment chose unless `--clearnet` is given (a proxy variable alone does not choose it), and sends through the app's guarded session (protected-mode proxy, kill switch, `query.wikidata.org` only, the answer streamed against a byte cap and a whole-read deadline). Rows a loader could not read back are skipped one by one, the file is read back with the app's own loader before it is swapped in, and a failed or empty run writes nothing. Three more reach the network and write nothing the app reads:
  `scripts/verify_worldbank_indicators.py` (`api.worldbank.org`, to check the curated indicator codes),
  `scripts/analysis/phase2_verifier.py` (a HEAD or GET of each URL in an extracted references file) and
  `scripts/check_upstream_updates.py` (`api.github.com`, run by the weekly freshness CI job, never on a user's machine).
  `scripts/analysis/run_stage_a.py`, the catalogue kit the maintainer runs on their own machine, makes one informational GET to
  each of four fixed hosts (`PROBE_HOSTS`: `pypi.org`, `feeds.bbci.co.uk`, `www.lemonde.fr`, `theanguillian.com`) with no
  robots read, and a child `pip install -r requirements.txt` that reaches PyPI whenever its requirements stamp is missing or changed; the feeds it judges go
  through the ethical fetcher. Four import a socket library for loopback only, or for no
  connection at all: `scripts/apply_update.py` (a TCP connect to the app's own port on `127.0.0.1` or `::1`; its `git fetch` is
  the App updates row above), `scripts/fault_harness.py` and `scripts/ui_clickthrough_run.py` (test harnesses talking to a
  throwaway app on `127.0.0.1`), and `scripts/analytics45_generate.py` (it imports `socket` to install a tripwire that refuses
  every non-loopback connection for its whole run). Scripts that a user or operator runs for the app take the guarded path
  instead, behind an `--online` flag that is the run's consent: `scripts/stat_news_check.py` (the ethical fetcher, robots
  read), `scripts/thesaurus_build.py` and `scripts/build_place_gazetteer.py` (above), and `scripts/uspto_precondition_check.py`
  (row 1001, the 0.7 patents precondition: the guarded session held to `data.uspto.gov`, `api.uspto.gov`, `bulkdata.uspto.gov`
  and the CPC site, no key ever sent, the first bytes of one daily file read by `Range`, nothing kept but the report). A ratchet keeps this list whole:
  `tests/test_network_consent.py::test_no_new_socket_capable_importers_in_scripts` fails on any new script that imports a
  socket-capable library until it is listed there with a written reason and named in this paragraph.

  **Not a lane of the app either: the 0.4 release run reads one Hugging Face URL.** The Diagnostics release run
  (`POST /api/diagnostics/release-run`, an acceptance run the operator starts by one press; the press passes the one network consent,
  whose text names "the probes") has an online-probes phase that is on unless the operator turns it off (`online_probes`). In it,
  `src/monitoring/release_run.py:_weights_digest_proposal` makes ONE `GET https://huggingface.co/api/models/<the roster repository>` for
  the repository's commit SHA, written into the run's report as a **proposal**: nothing edits `src/llm/weights_pin.py`, pasting a value
  is the maintainer's act. It goes through the ethical fetcher (`guarded_session`, on the operator's transport) with the host list
  `HF_API_HOSTS` (`huggingface.co` and nothing else), so a redirect to another host fails that read with a named refusal instead of being
  followed; it downloads no weights, which stay with the spawned process in the **Local AI install & weights** row. Code: `src/monitoring/release_run.py:HF_MODEL_API_URL` ·
  `src/monitoring/release_run.py:HF_API_HOSTS`.

  **No key-gated source, and Wikimedia Enterprise in particular (Q718 = a).** This app
  reaches Wikimedia only through the public, anonymous endpoints named in the Wikipedia
  row above. It does not use **Wikimedia Enterprise** — the paid, contract-and-API-key
  service — and it holds no API key, account or credential for any Wikimedia property.
  That is a V1-2 constraint applied deliberately, not an omission waiting to be filled:
  a key-gated source ties a local-first app to an account somebody administers, makes
  the operator's traffic attributable to that account, and cannot be reproduced by a
  reader who wants to check the same source themselves. The practical cost is stated
  rather than hidden: the anonymous Action API serves **50 pages per request** where a
  client holding `apihighlimits` is served 500, so this app's reads are ten times more
  numerous and correspondingly slower — and it stays inside the etiquette the service
  publishes for anonymous clients. Enforced by `tests/test_wiki_no_keyed_apis.py`.

  **The four calendar hosts that are never fetched.** `configs/calendar_feeds.yml` still
  ships `calendar.google.com`, `www.webcal.guru`, `cantonbecker.com` and
  `space.floern.com`, each with its dated record — and `src/events/feeds.py:_DEAD_DEFAULT_HOSTS` filters all
  four out of the loaded directory entirely, because their robots.txt disallows the paths
  in question (field-verified). They are removed, not merely skipped, so they never appear
  in the UI, the preflight or the auto-import. That is the host's own choice, surfaced
  rather than worked around.

  **The DuckDuckGo redirector is refused, not followed.** A result comes back wrapped in
  `duckduckgo.com/l/?uddg=…`. The app extracts the real target **from the query string,
  locally**, and refuses the redirector itself
  (`src/services/duckduckgo.py:DuckDuckGoSearch._unwrap_search_redirect`) — so the
  host is never fetched and never registered as a source.

  **A fixed-endpoint session refuses a redirect to a host it does not talk to.** The
  Wikipedia/Wikimedia client, the ORES client, the DuckDuckGo search, the five Wikidata
  loaders (the country-catalogue SPARQL query, source typing, the entity cache, the place
  gazetteer and the ring loader), the Hugging Face release check and the Ollama installer's
  release lookup and download each carry a host list.
  The wiki list serves several endpoints (the Action API, pageviews and EventStreams;
  `src/wiki/client.py:WIKI_SESSION_HOSTS`), and the ORES and DuckDuckGo lists
  (`src/wiki/ores.py:ORES_HOSTS`, `src/services/duckduckgo.py:DuckDuckGoSearch.ALLOWED_HOSTS`)
  are each **exactly the host of the one endpoint they build** (`ores.wikimedia.org`,
  `html.duckduckgo.com`), and so are the other five, and a test pins the equality:
  `src/analytics/wikidata_rings.py:API_HOSTS` and `src/catalog/wikidata_enrich.py:API_HOSTS`
  (`www.wikidata.org`; the second also serves the QID label resolver, which fetches the first
  module's URLs), `src/catalog/wikidata.py:WDQS_HOSTS` (`query.wikidata.org`) and
  `src/monitoring/release_run.py:HF_API_HOSTS` (`huggingface.co`) and
  `src/llm/installer.py:GITHUB_API_HOSTS` (`api.github.com`; GitHub answers a renamed
  repository with a redirect to `/repositories/<id>/…` on that same host, which stays followed).
  The installer's **download** is held to `src/llm/installer.py:GITHUB_ASSET_HOSTS`:
  `github.com` (the host of the address the release response names) and the two release-asset
  storage hosts GitHub has served from, `release-assets.githubusercontent.com` (recorded here
  on 2026-09-27) and, before it moved, `objects.githubusercontent.com`. They are exact hosts, no
  family, and they are the GitHub hosts the consent popup lists for the Local AI lane
  (`src/static/net-hosts.js`), which a test keeps equal to the two lists together, so the hosts
  you are told about are the hosts the install's own requests may reach. Because the address is
  a value the release response chooses, the list also decides which host that response may send
  the download to.
  The session checks the
  whole URL against its list **before every request, each redirect hop included**
  (`src/safety/fetcher.py:refuse_unlisted_host`): https only, no user name or password, port
  443 only, no `%` in the host, and a listed host. The URL is read by **both** parsers the stack
  uses (`urllib3`'s and `urlparse`'s; `requests` 2.32.2 and later connects to the host
  `urlparse` reads, older releases to `urllib3`'s) and each reading has to pass; a URL the two
  read differently is refused outright. An entry is an exact host or a leading-dot suffix
  (`.wikipedia.org` means any host under it, never the bare domain), written as a name of at
  least two labels. A refusal raises `RedirectRefused` before the request is sent and names
  the clause, never the address. **Not covered:** every other session built by
  `guarded_session` or `following_session` without a list: the bulk downloads and installs from
  request-chosen mirrors and CDNs (dumps, OSM, segmented downloads) and the statistics
  agencies' catalogue URLs (many hosts, none fixed).
  `tests/test_session_host_list.py:UNLISTED_SESSIONS` pins each with its reason, so a new one is a
  decision rather than an accident. The Wikidata, Hugging Face, GitHub, Wikipedia/Wikimedia, ORES and
  DuckDuckGo lists come from the URLs the
  code builds (and, for the installer's download, from the storage hosts recorded above), not from a
  live look at where those hosts redirect (the build sandbox cannot reach them), so a redirect they
  make to another host is never followed and fails the request like any other failure. **No list is
  wider than the consent popup's lane for it (R143, `tests/test_session_host_list.py`, which also walks every session built under `src/` and fails on a list that is not one of its rows)**: the wiki
  session names `*.wikipedia.org`, `wikimedia.org` and `stream.wikimedia.org`, ORES `ores.wikimedia.org`,
  and the search `html.duckduckgo.com`, so a redirect within `wikimedia.org` or `duckduckgo.com` to a
  host outside those is refused until the popup lane and the list both name it (the ORES client records it as the outcome `refused_redirect`, apart from a transport error). Whether any such
  in-domain redirect exists today has not been looked at live: an operator step, as for GitHub. **GitHub
  chooses the release-asset storage host and has moved it once:** when it moves again the download
  is refused, not followed, and the install says to use `ollama.com/download` until the list is
  updated; the registry entry `github-release-asset-hosts` dates the list (12 months) and says how
  to re-read it on a networked machine. The downloaded bytes are still checked against GitHub's
  attested `sha256`, so a different script is refused whichever host served it. Each loader reports it in its own way: the
  country-catalogue query and the release check carry the refusal text; the installer's release
  lookup and its download each answer 502 with a fixed sentence that names no host
  (`InstallerRedirectRefused`, with no cause and no context behind it, and only the class name in the log; every other failure of either fetch (an HTTP error answer, a dropped connection, a timeout, a redirect loop, a `Location` on a followed hop that `requests` cannot read, an answer that is not a JSON object) is `InstallerFetchFailed`, with no cause and no context either, its own fixed sentence, and only `HTTP <status>` or the exception's class name in the response and the log, R142. Measured with `requests` 2.34.2 and `urllib3` 2.8.0: the text of an HTTP error answer and of a connection that could not be made quotes the address, query included, and the download's address is a signed storage URL with its signature in the query; the other failures do not quote it today and are cut to the class name too, so that one rule covers all of them and a library release that starts to quote it cannot leak it. The library's OWN log lines are cut separately, by `src/ingest/urllib3_log.py`, and the filter fails CLOSED: it treats every carrier of a record as untrusted (the message, each argument of any type, the exception and the stack: the header-parsing warning `Failed to parse headers (url=...)` carries the server's own header text, a `Location` with its signed query included, in an argument that is an exception and in `exc_info`, and the first build of this filter, in R142, cut the text arguments and let those two through, which the follow-up PR found and fixed) and carries a table of every log call `urllib3` makes on its nine loggers (read from the 2.7.0 and 2.8.0 releases, which `pyproject.toml` bounds with `<2.8.1`, the first release not read; registry entry `urllib3-log-shapes`). A record that matches an entry keeps its template and has each argument cut one by one (a target position keeps scheme, host and port at most, any other position keeps a number or `None`, cuts text, and becomes `<ClassName>` when it is anything else); a record that matches NO entry, or whose handling raises, has its message withheld whole (the logger, the level and the exception's class name stay, the arguments and every trace go, and the record is never dropped). Records of any other logger under the `urllib3` name pass through the same rule in the log-record factory, which cuts their message, arguments and traces but not an `extra=` attribute (`Logger.makeRecord` copies those on after the factory has run; no release logs that way, and the qualification test fails by name on a logger the filter does not list). It is tested against a real socket (a 302 with a signed `Location` after a malformed header line, with the filter off for contrast), and a test reads the installed library's source and fails by name on a log call, an argument, a keyword or a logger the table does not know; a CI job runs that test on the oldest release the range allows. Not covered, said so: a process that never imports `src.ingest` (one operator script, `scripts/analysis/phase2_verifier.py`, uses `requests` without it; `urllib3` prints nothing there unless the script configures logging), and the `httpx` logger, which logs full URLs at INFO for the loopback Ollama and vLLM clients (`src/llm/ollama.py`, `src/llm/vllm_client.py`; loopback, so no signed address)); the entity cache and the
  gazetteer count the request as refused and the ring loader as an error; the source-typing pass
  counts the source (`sources_refused`, with the class name `RedirectRefused` and no address, and
  the Diagnostics button shows "N refused" beside its tally); the QID label resolver declines the
  row as `redirect_refused`, apart from an ordinary failed lookup (`label_not_resolved`), and counts
  it (`lookups_refused`, with the class name `RedirectRefused` and no address).

  **What an OpenTimestamps submission reveals** is your IP and timing, to the calendar
  operator — the *act of submitting*, not the content: only an opaque SHA-256 digest of
  your content is sent, never the content itself. Route it over Tor if you are a source
  who needs anonymity.

  **The preview is gated too (invariant #14e).** After gating an action, every estimate,
  preview, validation, reachability check and autocomplete that runs *before* it is gated
  as well, because those egress first. That is why "Refresh exact sizes" is named on the
  Wikipedia row, and why the robots **preflight** (`src/monitoring/feed_preflight.py:_feed_targets`) is named
  on the calendar and market rows whose hosts it reads. A refusal by the kill switch is
  reported as a kill-switch refusal, never as the remote server's failure.

  **Two endpoints that exist only because they are switched off.** DuckDB would fetch
  its own extensions from its extension repository on first use; the columnar store opens
  every connection with `autoinstall_known_extensions`, `autoload_known_extensions` and
  `enable_external_access` all **false** (`src/analytics/columnar.py`), and the one
  extension we use is loaded from a locally bundled, SHA-256-verified binary.
  `huggingface_hub` pings its own telemetry endpoint by default; the weight-download
  subprocess sets `HF_HUB_DISABLE_TELEMETRY=1` (`src/llm/vllm_lifecycle.py`). Both are
  worth stating because "we do not contact it" is a property of a setting here, not of
  the absence of code, and a dependency upgrade can quietly change a default.

  **Every ride-along that has a switch now honours it (PF07, fixed 2026-09-30).** Calendars
  (`auto_import_calendars`), law (`auto_track_law`) and hazard feeds (`auto_track_signals`) were
  once un-switchable for two different reasons: the first two were read through
  `getattr(settings, …, True)` against a `SchedulerSettings` that defined neither, and the third
  existed but `PUT /api/scheduler/config` dropped it and answered 200 having changed nothing.
  All three are now real settings fields, declared on the request model, and shown as
  checkboxes in Settings → Advanced → Collection; the consent hover reads them like any other lane. The
  one lane with no switch by design is Markets (its bundled feed import is freshness-gated).

  **Named here because the running app never fetches them.** These host names are in the
  tree and are *not* endpoints: the GPL licence URL `www.gnu.org` in every file header;
  `github.com/ideotion/Open-Omniscience` in the bot User-Agent's contact field and in docs
  links (the `github.com` host itself is reached only on the local-AI row, by the installer's
  download URL, which is read from GitHub's response and is no literal of ours); `publicsuffix.org` and `db-ip.com`, recorded as the provenance of lists that ship
  **bundled in the repo** and are never downloaded; `graphml.graphdrawing.org`, an XML
  namespace URI; `open-meteo.com`, the CC BY 4.0 attribution the weather note carries;
  `wiki.openstreetmap.org` and `astral.sh`, named by a comment and by a docstring that
  explains what the code deliberately does *not* do; `origin.cpc.ncep.noaa.gov` and `www.naturalearthdata.com`, named by a
  parser docstring and by the artifact registry for files an **operator** supplies; the
  ~30 agency home pages in `src/stats/agencies.py`, which are descriptive metadata reduced
  to a registrable domain locally; the `en.wikipedia.org` citation links in
  `configs/world_timeline.yml` and `configs/world_events.yml`; and the fixture hosts in
  docstrings and self-tests. **Installers, maintainer tooling and CI** —
  `./install.sh`, `./install.ps1`, `scripts/` and `.github/workflows/` — reach `pypi.org`, the
  platform's package mirror, `api.github.com`, `raw.githubusercontent.com`,
  `api.nuget.org`, `query.wikidata.org`, `api.worldbank.org`, `download.db-ip.com` and
  `origin.cpc.ncep.noaa.gov`. That is a developer's machine, an operator installing the
  app, or a CI runner — never the installed app at runtime. `./install-offline.sh` makes
  zero network requests by design.

  **How this list is kept true.** The enumeration is derived, not remembered:

  ```
  grep -rnoE 'https?://[A-Za-z0-9._{}%$()-]+' src/ configs/ scripts/
  grep -rnE '^[A-Z_]*(BASE|URL|ENDPOINT|HOST|API|MIRROR|CALENDAR|FEED|DOMAIN)[A-Z_]*\s*[:=]' src/ --include=*.py
  grep -rnE '^\s*-?\s*domain:' configs/            # scheme-less; a URL grep cannot see these
  ```

  The third line is not decoration. `configs/markets_sources.yml` carries 112 sources as
  bare `domain:` values with no `rss_url` at all, so **a sweep for `https://` literals sees
  none of them** — and `src/ingest/crawl.py:crawl_source` still reaches every one at
  `https://<domain>`. Any future guard that greps only for URLs inherits that blindness.

  `tests/test_security_endpoint_enumeration.py` re-runs that sweep on every CI run and
  fails when a host literal in the tree is absent from this table, when a URL-bearing
  config file is not named here, or when this table and the consent popup's hover disagree.
  Every exemption in that test states its reason in a sentence a reviewer can disagree with.

## Logins saved for other programs (`.netrc`)
- **The app's web requests carry no login from `~/.netrc`** (`_netrc` on Windows, or the file `NETRC` names) (row 1534). The library the
  app fetches with, `requests`, looks there for each request whose caller gives no login, even when the address carries
  one, and again at every redirect, and sends what it finds; a `default` entry there matches every site. `NoSavedLoginSession` (`src/ingest/__init__.py`) does neither, and both of the
  app's kinds of session are one (`EthicalFetcher`'s and `GuardedSession`), so it holds for articles, feeds, robots.txt, laws,
  calendars, Wikipedia, maps and every dataset, connected directly or in protected mode. The system's proxy and certificate settings
  still count, and a login written in a feed's own address is still sent to that address's host.
- **Affected: 0.2.0 to 0.6.0.** A site named in the file received its own saved login; with a `default` entry, every site the app
  contacted received that one, over plain http as well, and in protected mode too, where it could tell the sites who you are.
- **The programs the app starts** (`pip` and `uv` for the vLLM install, the model weights' downloader, `pip` in an update) and the
  installers' own `pip` are given `NETRC` pointing at an empty file. So a package mirror that needs a login must have it in its address
  in your pip settings (and also in uv's own, `UV_DEFAULT_INDEX` or `uv.toml`, for the vLLM install), not only in `.netrc`.
- **Not covered: `git`,** which fetches the app for the installers and for a source install's update. `git` reads the file itself and
  offers a login only when the server answers that it needs one; the app's public repository does not. Nor is `curl` in Ollama's own
  install script, if your own `.curlrc` tells curl to read the file. A Hugging Face sign-in is
  separate: the weights' downloader uses one only if your own settings lead to it (`HF_TOKEN`, `HF_TOKEN_PATH`, `HF_HOME` or
  `HF_HUB_CACHE`), and sends it to Hugging Face, or to the mirror you set in `HF_ENDPOINT`. The other clients read no such file:
  `httpx` (this computer's AI engine only), Python's `urllib` and `http.client`, and the mail import.
  Enforced by `tests/test_no_saved_login_row1534.py`.

## Data at rest & airplane mode

- **Encrypted by default (SQLCipher 4).** A new corpus is created encrypted, opened with
  a passphrase the user chooses at first launch and re-enters at every start. Running a
  **plaintext** store is an explicit opt-out that requires typed confirmation of the risk.
- **What the passphrase does not cover (row 1390).** The passphrase encrypts the library, its custody log, the log's local anchor
  book, its source stores and the app's signing keys (row 1497: the anchor book and the signing keys are done by the encryption, or at the next unlock of a library already
  encrypted). Ordinary files beside them in the app's folders are **plain text on the disk**: the reader's annotations, bulletins
  and drafts, the Home briefing (article titles and links), word lists and calendars, some settings files, what Diagnostics
  saved, and logs, reports and working files, which can name sources and articles; downloads are not encrypted either. Only full-disk
  encryption protects these files. **Version 0.6.0 showed "Every store is encrypted" without saying this.**
- **The task manager's totals by day (R1256).** `live_stats_days.json` in the data folder is one of these plain-text files: for each of the
  last 90 days, how much was downloaded, analysed, imported and asked of the local AI (older days leave with the next count). It holds
  numbers only, so it names no source and no article, but it shows on which days the app was used and how much. It is in no backup and no
  diagnostics export. The emergency wipe and the secure uninstall both erase it, with its lock file, also in a folder the app shares with
  other files. The app that did the erase writes nothing there again until it is started anew; another copy of the app that is still
  running can (R792). Enforced by `tests/test_live_ai_and_days.py`.
- **The app's locks and its own reads of the library's files (rows 1721 and 1742).** On Linux and macOS a program loses every lock it holds
  on a file when it closes any handle of that file, so a check that opens and closes the library drops the app's own locks. In 0.6.0 to
  0.7.1 the Import page, the diagnostics archive and, in rarer cases, the single-file restore and (0.7.1 only) the list of leftover copies
  did this (in 0.2.0 to 0.5.0 ordinary use of the app did; most of that was fixed in 0.6.0). Up to 0.7.1, a backup could drop the app's
  locks on its library when a model, dump or map was a hard link of it; for an Ollama model file, showing the list of models could too. Only
  a second program that used the same library at that moment could do harm: it could act as if the app were not using the library, and what
  the app had just saved could be lost. These checks and backups now read such files through handles that are kept, or closed only when
  nothing in the app has the file open. A model file with a single name is closed like any other file: on a drive that does not count names,
  with a folder mounted at two places, with the models folder set to the data folder itself, beside the library file, or when the second
  name is removed at that very moment, this can still drop a lock. Keep one program on a library at a time (row 1678).
- **A library kept in another folder with `DATABASE_URL` (rows 1619 and 1642).** The app keeps its source stores (`wiki.db`, `law.db`, `osm.db`,
  `medical.db`) in its data folder wherever the library lies, and the encryption, the status, the finish at the next unlock and the
  backup's check look for them there. Encrypting one needs free room for three copies of it; a failure keeps the store as it was and is
  tried again at the next unlock, and the unencrypted `pre-encrypt-*` copy is in the panel's list, where it can be erased. Unencrypted files
  beside the library, or an `open_omniscience.db` in the data folder, that the app does not use are named by Settings of an encrypted library and
  left as they are, since they may be an older copy of your data or another program's. Libraries that share one data folder share its source
  stores, custody log and anchor book: the first one unlocked with a passphrase encrypts them with it, and a library with another passphrase,
  or none, can then not open them.
- **Unencrypted files an encryption leaves behind (row 1497).** "Encrypt this corpus" does not touch older copies made while the
  library was unencrypted. The panel now looks for them and lists each one (`src/safety/leftovers.py`): the `pre-encrypt-*` copy the
  encryption keeps on purpose, a restore's `pre-restore-*.db`, what a repair, a rebuild or an unfinished encryption left, an earlier
  copy of a library part, a working folder a cut-short backup, restore or snapshot left, the anchor book (`anchors.db`) and a signing
  key stored in plain form. What a file is comes from its bytes and from the held passphrase, never from its name; one that cannot be
  read is listed as "could not be read". **The list erases nothing by itself and there is no "erase all"**: each file has its own button and
  its own question. A copy of a database is erased only after that database opens with the passphrase and passes SQLite's quick check;
  a `pre-restore` copy made since the last import that completed with a clean check is kept; the anchor book and the keys are never
  offered, because the app uses them. An erase overwrites the file, then deletes it, and says so when it could not or did it only in
  part. A working folder is walked through handles it holds, never by path, so a link or a folder put there meanwhile is not followed,
  and the files the app itself uses are refused by identity whatever name led to them. A copy that an encryption left when it stopped
  after removing the database's log may be the only complete one, so it is never offered. A file or folder that could not be looked at
  (a link in the place of one of the app's files, a folder that cannot be read) is counted beside the list. **Limits:** an SSD
  or a copy-on-write file system may keep old blocks; a copy moved or made elsewhere by the person is not found, nor is a backup folder
  the app no longer remembers or one that is not connected; a repair, rebuild or restore stopped after its last write is offered only
  ten minutes later; a working folder whose note names another computer or container cannot be told from one that was stopped, so it is offered
  too once it has been quiet for ten minutes: do not erase one while the app on that other computer exports or restores there; a file or folder of the app's that someone who can write in the data folder renamed to one of these names can be taken
  for what its name says; on Windows a folder is checked by identity but not held, so a program that can write in the data folder could still swap one between two
  steps, and a folder in a backup location, where others may be able to write, is therefore not offered for erasing there; elsewhere one is
  offered only when it holds the app's own note.
- **Encrypting a copy where it is (row 1497).** A whole copy of a database in that list can be encrypted under its own name, with the
  passphrase the library is open with, instead of being erased (`encrypt_tool.encrypt_copy`). The encrypted file is made beside it, passes
  SQLite's quick check and has the same tables and row counts, is flushed to the disk, takes the name and is read back; only then is the
  unencrypted one overwritten and deleted, and no other unencrypted copy is made. A failure before that puts the copy back as it was; if
  it could not be put back or deleted, the app says so. A file that does not pass SQLite's quick check, one a repair set aside as damaged, and a file on a
  drive without hard links (FAT, exFAT) are not encrypted this way: the first two can hold rows a new copy would lose. **Limits:** where a
  folder cannot be flushed (Windows), the unencrypted file is deleted and not overwritten, and the app says so; an SSD may keep old blocks; a
  stop between the two steps can leave the unencrypted file under a second name (`….replaced-<time>`), which the list shows.
- **The weekly removal of pre-restore copies (row 1497).** One older than a week is removed by itself only if it is older than the last
  import that completed with a clean check; one not proven encrypted is overwritten first, and one that cannot be overwritten stays and
  is counted. The removal by number (the three newest are kept) follows the same rule; one not proven encrypted is left to the idle pass, which overwrites it first. A restore
  made outside the import queue counts like such an import when it completed and its whole-library check found no problem. Until one of
  the two exists the copies stay, and the lists show how many there are and the room they take.
- **A database reached through a link (row 1505).** When a database's name in the data folder is a symbolic link, the real file is
  encrypted in place and the link stays; the file is pinned by device and inode for the whole step, so a link changed meanwhile stops
  it; a link that leads nowhere, or not to an ordinary file, is refused before anything is made. **Limits:** the app cannot name the old
  file an earlier version left, and the panel says where to look; a second name of the same file (a hard link) keeps the unencrypted
  content, which is said before the person confirms and again after.
- **The browser's own cache is outside the encrypted store (row 1025, R1020; row 1027, R1021).** The app is read in a
  browser, and a browser keeps what it caches on disk, in plaintext, beyond this app's reach and beyond the panic wipe.
  From 0.7 every response outside `/static/` (every `/api/*` answer, the reader and article pages, the app's own pages) is
  sent `Cache-Control: no-store`, set by one middleware over whatever a route sets, with the few exceptions listed and
  pinned (`src/api/main.py:_BROWSER_CACHE_ALLOWED_PATHS`, `tests/test_no_store_row1025.py`); the answers made outside that
  middleware (the catch-all error, the lock gate, the serving gate) set it themselves. Static assets carry no user content
  and stay cacheable. With search history off, the open search tabs (queries, filters, article ids) live in the
  page's memory only; with it on they are kept in the browser's storage, and clearing the history clears them too. The
  panic wipe (first, before the server's wipe) and an uninstall that wipes the data remove the entries this page stored
  (`_wipePageStorage` in `src/static/app-backup.js`: the search tabs, Lead provenance, the Climate place, the simple view's
  open search). **Limits:** the browser's own history keeps the address of every page opened, and those addresses can carry
  a search (`?analyze=`, `?corpus=`) or an article id; anything cached before 0.7 stays where it is: **versions up to 0.6.0
  let the browser keep read articles and search results in its cache**, and the search tabs in its storage whatever the
  history setting. When another open window of the app removes the stored tabs (a history clear, a wipe), every other window re-reads
  the setting and does not store its own tabs again until its reader changes one; the panic wipe also clears the page's
  storage a second time once the server has answered. The simple view keeps its open
  search in the browser's session storage, which a browser may write to disk for session restore; the wipe removes it. The wipe and uninstall texts say this and how to clear them (the browser's own *Clear
  browsing data*: cached files and history).
- **No recovery.** There is no recovery and no decryption alternative for the passphrase.
  A lost passphrase costs re-collection time — the corpus is rebuilt from the web, not
  from us — so no recovery key (a second decryption surface) is added.
- **Threat model.** At-rest encryption protects a **seized or copied file** (a machine
  that is off, or a stolen disk image). It **cannot** protect a **compromised, running
  session** — once the store is unlocked the key is in memory. There is deliberately no
  wrong-passphrase rate-limiting: an attacker who can brute-force already has the file and
  works offline, so backoff would only punish the honest fat-finger user; the honest lever
  is passphrase length, which the create flow guides.
- **A corpus segment's recovery copy (R854, R888).** When a crash leaves a segment file torn beside its journal, the app
  confirms the repair on a byte copy of the file and its journal in `<data>/corpus/recovery`, inside the data folder on the
  segment's own volume (never the system temp folder, the user profile or another volume), then removes the copy; a copy a
  crash leaves is removed at the next unlock. The copy is the same bytes under the same key as the segment: no decrypted or
  re-keyed form is ever written, and a copy is plaintext only when the corpus itself is plaintext. On POSIX the folder is
  0700 and the copy 0600. On Windows the temporary recovery copy inherits the data folder's access rules, exactly like the
  corpus files beside it (a `recovery` folder someone else made there keeps the rules they gave it; making one needs write
  access to the corpus folder). A data folder on a shared or FAT drive is readable by whoever can read that drive. On Windows
  no copy is made on a volume whose files have no stable identity (FAT, exFAT, a network share: only NTFS and ReFS) or when a
  folder above the recovery folder is a junction or a link: a torn segment then stays unavailable, its file untouched.
- **Encrypting in place, or removing a file, is not wiping the disk** (open-on-main row 86). When a plaintext corpus is
  encrypted in place, the earlier plaintext file and the app's temporary files written while it was plaintext (the
  analytics offload folders under `duckdb_tmp`, SQLite's own temp files) are deleted, never overwritten: the app closes
  the serves that hold them and removes their folders (`src/scheduler/release.py`), and nothing it can do from a file
  system API reaches the blocks those files occupied. Until the disk reuses them, their plaintext may be recoverable from
  a seized disk, exactly as an old database's freed pages are, and so may the escape-hatch snapshot's once it is deleted.
  Full-disk encryption that was on when those blocks were written protects them (turned on later, it reaches them only through
  an in-place re-encryption of the disk); overwriting free space may help and is not reliable on
  SSDs or copy-on-write file systems. The encrypt panel says so beside its escape-hatch note and the
  panic wipe beside its free-space offer (×12). The panic wipe's full rewrite overwrites what is still a file, and the same
  limit applies to what is not. The operator CLI `scripts/encrypt_db.py` must run with the app stopped: run beside a live
  app it replaces the file under it, and the app's plaintext-era serves and folders stay until it restarts.
- **A separate database that was not encrypted is overwritten in full by the panic erase (row 1610; fixed in 0.7.1).** The custody log and
  the separate stores (`custody_log.db`, `wiki.db`, `law.db`, `osm.db`, `medical.db`) are erased as encrypted databases are: the first page,
  which holds the salt, and the logs are overwritten, and the file is deleted. Without the passphrase, that makes an encrypted one
  unreadable; with it, see the limit on the panic erase of an encrypted library (row 1579). One that is not encrypted (a library never encrypted, or one
  whose encryption stopped partway) has no key to destroy: once the keys are gone it is overwritten in full, and the report names it
  (`separate_stores`) with what became of it, a stop or a failed write included. It is judged by its own first bytes, and by the rest of the
  file when those say nothing. No crypto-erase sentence is said beside it. The limits of an overwrite stay: an SSD, a copy-on-write file system or
  a snapshot may keep old blocks, and pages SQLite freed or moved before the erase are out of reach; full-disk encryption is the remedy. A kill of the
  app during the overwrite leaves the rest of the content in the freed blocks. On Windows the main library, when it is not encrypted, still
  gets its first page only, and the result says so. **Before 0.7.1** such a store got its first page only, and
  the result did not say so: 0.6.0 and 0.7.0; in 0.2.0 to 0.5.0 the main library too (the custody log since 0.2.0, the others since they exist,
  0.4.0 or later). Treat an unencrypted library erased by one of these versions as recoverable from that disk unless full-disk encryption was on.
- **Limit of the panic erase of an encrypted library (rows 1579 and 1627).** The erase overwrites the first page of each encrypted database, which
  holds the salt its key is made with, and its log, and deletes the files; the other pages are not overwritten. Without the passphrase no page can be read, as long as
  it cannot be guessed. *0.2.0 to 0.7.1 (the older versions from reading their code):* in ordinary use the database's log was emptied at
  checkpoints and deleted when the library was closed, without being overwritten, and its freed blocks can hold earlier copies of the first page. Someone who has the disk and the
  passphrase can use such a copy to read the pages that are still there. Measured on Linux, ext4, a 40 MB made-up library, straight after the
  erase: 2,530 of its 2,531 pages could be read this way; on a file system mounted to discard freed blocks at once, none. The free-space overwrite offered after the erase was refused in
  these versions when the erased library was encrypted, because the app then counts as locked.
  *Since 0.7.2, the log:* before the app empties the library's log it overwrites, in place and written through to the disk, every copy of the first page in the part of the log about to
  be given back (`src/database/log_scrub.py`): at the checkpoints it runs itself, at the end of an import and at an ordinary close; and the short journal SQLite
  writes when a new library is switched to a log is overwritten too (not on Windows). In the same test, which had no import and no safety copy, no copy was left, before and after the erase. **It does not reach the old library file an import
  replaces:** every import builds the new library beside the old one and puts it in its place, and the old file's first page, with the same salt, is freed as it is; so is the first page of a
  safety copy (`pre-restore-*.db`) or of a working copy the app removes by itself. After an import, someone who has the disk and the passphrase should be expected to find a copy, and the free-space
  overwrite is the step against it. It does nothing for
  copies a version before 0.7.2 left on the disk, does not run at all with an SQLite engine older than 3.51.3 (sqlcipher3 0.6.2 and 0.6.3, which an install that does not follow the lock file may still have) or on a drive that gives files no number of their own (some network drives), and does not reach: what the very first connection of a new library writes, if it writes before the app is ready; a log that a reader is still reading from at that moment (it is emptied, and overwritten,
  later), a save made in the moment between this overwrite and the emptying, a log the disk was too full to overwrite, the part of a log above 64 MiB that SQLite cuts off by itself when a save starts the log again, the log of a large save that was undone and followed by no other, this overwrite itself being killed, a process that is killed or loses power between SQLite's own emptying and the next start, the logs
  of the other encrypted databases (the custody log, the separate stores) and of the working copies the encryption, repair and salvage tools make (the repair's own fold of a log included), and what an SSD, a
  copy-on-write file system or a snapshot keeps elsewhere. *Since 0.7.2, the free-space overwrite:* it runs after the erase of an encrypted library too, from the settings page and from the lock
  screen, behind the same rule as the wipe (this server's Origin and the per-start token) and only after a panic wipe in the same process. It first waits, at most 45
  seconds, until the app has closed the files it deleted, because their blocks are not free before that, and says so when some were still open
  (`files_still_open`; on macOS and Windows only the ones the erase itself keeps are counted). The `panic` command line offers no overwrite. The tab the wipe was started from is cleared of what it showed;
  the browser may still hold it in memory until the tab is closed, and other tabs and windows of the app keep what they show. It writes on the data folder's drive only, and the result says so when the
  library file was on another one (`library_elsewhere`). It can take hours on a large disk; a page whose request was cut off asks how it ended. One pass left readable copies in tests: it always leaves 64 MB free and the file system may reserve more; a pass that a write error or the file system's largest file size (4 GB on FAT32) ends early leaves more, and is counted as a pass. Three passes left none in three
  runs on a 400 MB test disk, and in 6 of 9 on one of 172 MB, where the unwritten 64 MB weigh more; so they guarantee nothing, and three are what the app recommends. The erased library's encrypted
  blocks themselves can stay in the part an overwrite leaves unwritten: on a 400 MB test disk about three quarters of a 40 MB library's were still there after one pass and after three. Without a
  copy of the first page they cannot be read, with the passphrase or without. Not measured on Windows, macOS or a real SSD. Full-disk encryption that was on
  when the data was written protects against someone who does not also have its key. The Secure uninstall has the same limit; its optional
  overwrite was not tested. **That overwrite is the uninstall's last step (row 1646):** keys and the data folder, the store, the library
  file, the `.venv` and the app folder go first, in that order. It fills only the drive the data folder was on; a store or a library
  erased on another drive is named in the log as not covered. Its file is made in a private folder in the data folder, or, once that is
  gone, in the nearest folder above it that is still there, on the same drive and the one seen before the erase; the file has no name
  while it is written (on Windows the system deletes it when it closes), so the space comes back if the overwrite is cut short. The
  uninstall's log is written as each step ends: a log with no "uninstall watcher done" is that of an erase that was interrupted, and
  what no line names as erased may still be there.
- **A crash of the running app leaves no core dump where the platform allows it** (2026-10-06; by platform below). Once the store is unlocked its passphrase and key are in
  the memory of the process that opened it, and a native crash (SIGSEGV, SIGABRT, SIGBUS) asks the kernel to write that
  memory out as a core dump, to a file or to a program that keeps it for weeks (systemd-coredump, apport, abrt). So every
  place a process can come to hold the passphrase (the server, whether `_serve` starts it or the uvicorn command line does,
  through the application's start; the restore child; the OSM scripts; the encrypt command; and the store's own functions
  that hold a passphrase or give a key to the engine, which a key typed into a request reaches before anything holds it)
  sets `RLIMIT_CORE` to **exactly 1**, soft and hard, in its own process, before the passphrase is read or given to the
  engine (`src/monitoring/core_guard.py`); every child inherits it. The value is 1 and not 0 for a measured reason: the kernel
  ignores the limit for a piped handler except at exactly 1, so `ulimit -c 0`, the usual advice, leaves a full dump in
  the handler's hands. There is no option and no launcher line to turn it off. Where the hard limit is already 0 (a
  launcher that ran `ulimit -c 0`) the limit cannot be set, and the process asks the kernel not to dump it
  (`PR_SET_DUMPABLE 0`): weaker, because `exec` resets it and a child is dumpable until it asks too, and the boot record
  names which mechanism a session ran under (`core_guard`), so "no dump" is never read as "no crash". The forkserver the keyword re-index workers are forked from engages the same guard when it starts, and each worker engages it first, so that case is covered too, except where the forkserver was started earlier by another module (the preload is read once, at the server's start) or the interpreter does not load it (CPython 3.11 and 3.13.0 ignore the forkserver's `sys_path` and swallow the `ImportError`); neither holds a passphrase, since the environment a child is started with no longer carries one (below). **On Windows**, which has no per-process core limit, the guard sets `SEM_NOGPFAULTERRORBOX` in the process error mode (children inherit it) and clears the C runtime's report of an `abort()`, so a crash is not handed to Windows Error Reporting; those two settings were not measured against a real Windows crash (a fail-fast exit is Windows's to report, and a system-wide LocalDumps setting may still apply). **On macOS** the limit applies and the dumps would go to `/cores`; that was not measured here. The Ollama and
  vLLM servers, the weights download, the Ollama installer script and the uninstall watcher inherit the limit like any
  child, and are NOT handed the passphrase (`OO_DB_PASSPHRASE` and `OO_KEY_PASSPHRASE` are dropped from the environment they are given,
  `model_store.child_env`; the restore child and the OSM reference run, which need it, are given it by name; the fixed
  local read-only tools the app runs for seconds, such as `nvidia-smi` and `journalctl`, and the app's own code inherit
  the server's environment, each listed with its reason in `tests/test_child_env_passphrase.py`; and since the store module moves the
  two variables out of the process's own environment when it first reads them (`secret_scrub.take_from_environment`), a child started
  by `exec` with that environment, such as the standard library's resource tracker, begins without them too: the app reads them with
  `env_secret`, and only the data-drive restart, which is this program again, is handed them, by name): a crash of one of them
  leaves no dump to examine either (the kernel's log and the launcher's exit record still say a process died of a signal). What this does not cover: a dump taken by a debugger or a dump tool the user runs against the process (the limit stops the kernel's dump of a crash, not a tool that reads the process's memory), anything the limit of 1 leaves (the kernel aborts the dump itself and writes nothing, measured, but a platform without a limit is held only by the settings named above), a dump the OS kept before this version ran (`python -m src.monitoring.core_guard` lists the names, sizes
  and dates of what the machine holds and opens nothing), a hibernation image, swap, a crash kernel's capture, a
  hypervisor's snapshot, root raising the limit, and a process that holds a passphrase and reaches none of the places above
  (a script of an operator's own that reads one and never gives it to the store).
- **The passphrase is kept out of the records the app writes.** Every place an exception becomes a text a file keeps (a
  log record, the error journal, a job's status, a run journal, the crash trace) takes the passphrases the process holds
  out of it where the text is made, in every shape the code writes one in (as typed, as an SQL literal holds it, as `repr`
  and as JSON write it), BEFORE the cut that keeps the first or last part of it, and writes the exception's class and none
  of its words when the scrub cannot run (`src/monitoring/secret_scrub.py`). A passphrase too short to take out of a text without
  taking the text with it (under four characters, whitespace not counted; an older store's passphrase, which the unlock accepts
  and holds, can be one) makes every record that holds it withheld whole, in every helper and in the filter. A last check stands in front of every log
  handler the app builds, the server's own included (`SecretFilter`: it hands the handler a scrubbed copy of the record and
  leaves the record as it was; the error journal's handler scrubs its own records and stands beside it, and the journal's
  records from before any of this existed are scrubbed when the debug bundle reads them). It knows only the passphrases the
  process holds: a passphrase typed into a request being served is the call site's to take out
  (`tests/test_p0_validation.py` reads the functions that hold one). It stands in front of the handlers that exist when a
  process first holds a passphrase or gives one to the engine (the last-resort one, which writes to `stderr` before the
  journal is installed, among them) and of every handler built after that, a library's included (the constructor of
  `logging.Handler` is replaced once for the purpose); a handler built before then that no logger holds is not covered. The
  server's access line is written by a formatter of ours (`src/utils/access_log.py`), because the server's own raised for
  the record the filter hands it when it withholds a line. The
  copy it hands a handler needs Python 3.12, which the project's floor (3.13) is above and a test pins; below it the filter
  writes the scrubbed words into the record itself. The server's access line and its WebSocket lines name a request by a standard method and the route template, never the path or the query the client typed, and the client only as the address it parses to (`src/utils/access_log.py`, `src/monitoring/request_label.py`); the same wording is used by every diagnostic that names a request. A passphrase that cannot be written as UTF-8 (a lone surrogate) is
  refused with fixed words at every place the code turns one into bytes or hands one to something that does (the key
  derivations, the store's key, the encrypt tool's `ATTACH`, the release run's hand-over to its child), because the error
  Python raises for it names the character and holds the whole text. A failed unlock,
  a failed create and the crypto-erase also close the columnar cache's open connections, which keep their key inside the engine
  until they are closed (one in use at that moment is left open and named in the log).
- **The controls do not wait behind slow requests (row 1337; 0.7).** Airplane mode, Stop collection, the power button and the panic
  wipe run on threads of their own (`src/api/control_lane.py`), not on the 40 shared ones that slow searches and exports can all hold:
  with 60 whole-library exports asked for at once they used to wait 31 s. The kill switch is set as soon as a press has passed the
  Origin, token and confirmation checks, before anything that can take time. Going offline wins over every request to go online that
  reached the server earlier, however late that one is carried out; going online stays a later, deliberate act. A panic wipe sets the
  same switch first and never sets it back: if the erase fails or is refused, the app stays offline and says so. Ctrl-C during a wipe
  closes the app once the erase has finished; a stop signal from the system, or the power button outside
  Windows, still ends the app after 30 seconds, whatever is running. The wipe also ends
  the child processes the app started (`src/safety/children.py`), because they hold article text (not an update's helper, the uninstaller's
  watcher or Python's own resource tracker, which hold none), and until the app is opened again it starts no new reader, re-index worker or model server, whether or not the erase succeeded; airplane mode ends the ones that
  fetch or read fetched content and leaves an analysis of the library running. The browser has a limit too, six connections to one
  address, so while one of these presses is on its way every open page of the app drops its own unfinished reads and asks for them
  again after (`src/static/oo-token.js`; a heavy one may then be told that the server is busy); a write is not dropped, nor one of the three exports the server makes one at a time. The one
  exception: going offline from a page also drops an unanswered request to go online asked for earlier in any open page, because the
  server could not tell that it is the older one, and a request to go online whose page has closed the connection opens nothing. Limits: while the
  server is stalled, two presses made in two different programs can be read in the other order, and a connection closed a moment ago may not be noticed; six exports or writes that all
  stall still hold the browser's connections, and a computer that is out of memory or whose drive does not answer can still delay a press.
- **Airplane mode is a socket-level kill switch, not just a per-call convention.** When
  offline is engaged, `src/ingest/airplane.py` installs a process-wide guard over
  `socket.getaddrinfo` / `create_connection` / `socket.connect(_ex)` — and, since
  2026-07-25, over `http.client.HTTPConnection._tunnel` and PySocks' `socksocket.connect`
  as well, because a proxied connection negotiates its REAL destination at an
  application-protocol layer the first three never see. Since 2026-11-08 (R619) it also guards
  `http.client.HTTPConnection.putrequest`: a plain `http://` URL through an HTTP proxy
  (Privoxy chained to Tor) is sent as `GET http://host/x` to the loopback proxy with no
  CONNECT at all, and before this a loopback listener received that whole request in airplane
  mode. While airplane mode is on, every request target that names its own destination
  (anything but origin-form `/path` (never `//`), exactly `*` or empty, so absolute-form and
  `CONNECT` included), and every request whose method is not an RFC 7230 token, is refused
  whatever host it names, `localhost` too, because a proxy chained upstream forwards that name
  like any other. For the same reason a CONNECT tunnel, or a SOCKS connection with a proxy set,
  to a LOOPBACK destination is refused in airplane mode too (until then it was let through). Not covered: clients that do not sit on `http.client` (httpx, used
  only by the loopback-only LLM clients), and an origin-form request whose `Host` header an
  intercepting (transparent) proxy reads as the destination; this app never configures one.
  Since 2026-11-09 (R638) the same `putrequest` point also covers a **keep-alive connection opened
  before the Stop**: such a connection met the connect guard while it was still transparent, and a
  pooled `requests` session went on fetching from the same host after airplane mode was engaged,
  because an origin-form request on an open connection resolves, connects and tunnels nothing. While
  airplane mode is on, a request on an open connection is now refused, in fixed words, before a byte
  is written, unless its socket's peer is a loopback address AND its host is a loopback name or
  literal (the name alone is not trusted: `localhost.` or `localhost.localdomain` can be answered by
  DNS); any connection that tunnels through a proxy or rides SOCKS (read from the urllib3 connection
  too, because under TLS the socket no longer says so) is refused whatever name it carries. The switch is read where
  the request is written, so a Stop that lands after a caller's own check is met too. A Stop also
  closes the pooled connections of every `EthicalFetcher` session and every `GuardedSession`, so none is
  left idle. Only those pools are closed: any other client's pooled connection (a plain `requests`
  session, say `src/monitoring/preflight.py`'s) stays open, and the `putrequest` refusal is the
  barrier that keeps it from sending. A request
  whose first line was already accepted when the Stop landed finishes, as the Stop has always meant.
  **Residual, checked against the 16 socket-capable libraries the socket-importer ratchet
  (`tests/test_network_consent.py`) tracks:** this point sees only what is written through
  `http.client`. `requests`, `urllib3`, `urllib.request` (and so the OpenTimestamps calendar client,
  which submits through it) and `src/tui/panel.py` sit on it. The ones that do not: `imaplib`/`poplib`
  in `src/ingest/email.py`, which read the switch themselves instead (R640): before every command
  (login, select, search; user, pass, list) and before every message fetched, so a Stop during a
  live pull sends nothing further, closes the connection the pull opened without a LOGOUT/QUIT (that
  would be one more write to the mail server), and keeps the messages already fetched, marked as
  stopped by airplane mode. The one command imaplib sends on its own, CAPABILITY (from its constructor
  or from `login` when the server did not volunteer its capabilities), is held to the switch the same
  way, and a failure that surfaces after the Stop still keeps what was fetched. **The window (R647):**
  the switch is read, then the command is written; a Stop that lands between the two lets that ONE
  command go out (no second one can: the next read of the switch comes first, and the Stop has already
  shut the socket down). The live socket is registered for the Stop before its TCP connect starts (R652;
  the connect reads the switch every 0.1 s while it is in progress, and on Linux the Stop's shutdown aborts
  it outright, so a Stop cuts a server that never answers the connect at once (within 0.1 s elsewhere); a
  Stop landing between the last read and the connect call lets that one SYN out, which is then abandoned,
  and only the name lookup before it cannot be interrupted), and so before any TLS
  handshake (the switch is read again before the handshake starts, so a Stop that landed during the
  connect lets no TLS byte out) and before the greeting is read, and it stays registered until
  LOGOUT/QUIT has been answered; `activate_kill_switch` shuts it down at the TCP level (no LOGOUT/QUIT, no TLS
  close record), so a pull blocked on a server that stopped answering ends at the Stop, not at its
  timeout; every read and write also gives up after 60 s (`MAILBOX_TIMEOUT_S`). A command already on
  the wire when the Stop lands gets no answer read back; httpx
  in the loopback-only LLM clients; urllib3's opt-in HTTP/2 connection, which writes frames itself and
  is never turned on here (a test pins that); a bare `socket` port probe (`src/llm/vllm_lifecycle.py`, connect
  only, which the connect guard sees); and native code that opens its own sockets outside Python,
  which no Python-level guard has ever seen. **Why the raw socket `send` is not
  patched instead (option (b), declined):** it would run on every write in the process, the app's
  own server answering the browser included; it cannot see an HTTPS request at all, because an
  `ssl.SSLSocket` writes through the TLS library rather than `socket.send`; it would refuse in the
  middle of a request instead of before its first byte, leaving a half-written request on the wire;
  and through a proxy it sees only the proxy's loopback address, the very thing the request-line
  check already handles.
  **Lookups (R639, 2026-11-09):** while airplane mode is on, `getaddrinfo` is made only for no name,
  exactly `localhost`, or a loopback literal. `localhost` itself is answered from `127.0.0.1` and `::1`, never looked
  up as a name, so a hosts file without an entry for the family asked for cannot send it to DNS. A localhost alias the connect guard treats as local
  (`localhost.localdomain`, `ip6-localhost`) is refused before any lookup, in fixed words, because it
  is resolved from `/etc/hosts` only where that file lists it, and elsewhere the resolver sent the
  query to DNS (the connect to whatever DNS answered was refused, but the query had already left).
  So a local LLM address that names an alias (`OO_OLLAMA_URL` or `OO_VLLM_URL` set to
  `http://localhost.localdomain:…`), which the LLM clients accept as loopback, works online where the system resolves it and is
  refused in airplane mode: name it as `127.0.0.1` (the default) or `localhost` instead.
  The same rule applies to `socket.connect`/`connect_ex` and `create_connection` handed a host
  NAME, because CPython resolves that name in C, through libc and not through the patched
  `getaddrinfo` (S1's read: `connect(("localhost.localdomain", 80))` queried DNS in airplane mode):
  an alias is refused in fixed words, and `localhost` is swapped for the loopback literal of the
  socket's family before the real call.
  **The other calls that resolve in C (R641):** `socket.gethostbyname` and `gethostbyname_ex`,
  `gethostbyaddr`, `getnameinfo` (and `getfqdn`, which calls `gethostbyaddr`, so it falls back to the
  name itself as on any failed lookup), `socket.bind` handed a host name, and `sendto`/`sendmsg`
  handed one meet the same rule while the switch is engaged: no name, exactly `localhost` (answered
  from, or swapped for, its loopback literal) and a loopback literal pass; an alias is refused in the
  same fixed words; anything else, a remote literal whose reverse lookup would ask DNS included, is
  refused before libc. A REVERSE lookup of a loopback literal is a real PTR query too (glibc reads
  `/etc/hosts`, then asks DNS: security read A measured it for `127.0.0.2` and `::1`), so while the
  switch is engaged `gethostbyaddr` answers it as `localhost` without calling libc, and `getnameinfo`
  hands libc only `NI_NUMERICHOST | NI_NUMERICSERV` and answers the host as `localhost` unless the
  caller asked for the number; with both numeric flags on any literal, `getnameinfo` makes no lookup
  of any kind and passes unchanged (R645). A bind to any literal address is left alone (it sends
  nothing). The families whose addresses name no host pass like a loopback target on every patched
  call (connect, connect_ex, bind, sendto, sendmsg and the Windows proactor's two): AF_UNIX (a
  filesystem path) and AF_NETLINK (this machine's own kernel, R645). Netlink is local for an
  UNPRIVILEGED process, which the app is: with CAP_NET_ADMIN a netlink message can make the kernel
  itself transmit (an ARP or neighbour probe, a link brought up), so never run the app with that
  capability. Fails closed rather than open
  for the rest: a `bind` or datagram on AF_PACKET (raw frames onto the wire), vsock, CAN or
  Bluetooth is refused while the switch is engaged, and nothing in-tree uses one. And a datagram
  needs no connect, so `sendto`/`sendmsg` to a non-loopback destination is refused too, and so is a
  PySocks UDP `sendto` through a proxy (its relay socket is connected to the proxy, so the real
  destination is checked there). Still outside: a UDP socket `connect`ed before the Stop can `send`
  on it afterwards, like a keep-alive TCP connection, but unlike one it goes through no `http.client`
  barrier; nothing in-tree keeps such a socket. Code that calls the C module `_socket` directly
  (`_socket.gethostbyname`, a `_socket.socket` and its `sendto`) skips every patched point, as it
  does for `connect`; nothing in-tree does. **The server's own event loop (closed by R642):** `uvicorn[standard]`
  installs uvloop and uvicorn's default `loop="auto"` picks it, and uvloop resolves and connects in
  libuv's C code, past every patched point. `_serve` therefore pins `loop="asyncio"`, and the
  lifespan refuses to start on any loop that is not one of asyncio's own (fixed words naming the
  launcher and `--loop asyncio`), so a bare `python -m uvicorn src.api.main:app` no longer serves on
  uvloop. A server started with `--lifespan off`, or mounted inside another ASGI app, runs no
  lifespan, so neither the loop check nor the guard it arms: the **serving gate** (R644) answers
  every HTTP request with a fixed 503 ("started without its own startup … start the app with its own
  launcher"), and refuses every websocket handshake before accepting it (uvicorn answers it with 403), and any other connection type reaches nothing, until the lifespan's loop check has run, the loop serving the request is the stdlib's,
  AND airplane mode's guard is armed, which the
  lifespan now does before the first request, a locked store's unlock flow included. It is a pure ASGI
  middleware, so no route type goes round it, and it latches nothing (R649): all three facts are read
  on every request, so a guard taken out later closes the gate again, by its uninstall or by a real socket call written back over a patched one. Only the guard half is ever
  waived, under `OO_AIRPLANE_SOCKET_GUARD=0` (the documented opt-out, the one setting under which the boot never arms the
  guard); the loop half never is. `OO_NO_SCHEDULER=1` waives neither (R646): it stops the background scheduler and the boot's
  kill-switch engage (a headless or test process manages the switch itself, and boots online), but the lifespan, the deferred
  startup and the unlock install and arm the socket guard under it too, so an airplane mode engaged later on a headless instance
  is held at the socket like anywhere else. **Windows' proactor loop
  (R643):** the stdlib's proactor (what `loop="asyncio"` gives on win32) connects through
  `_overlapped.ConnectEx` (`WSAConnect` for a datagram socket) and sends datagrams through
  `WSASendTo`, never through `socket.connect`/`sendto`, and an IP-literal target skips
  `getaddrinfo`. Its two entry points, `IocpProactor.connect` and `IocpProactor.sendto`, are patch
  points with the same rules as `connect` and `sendto` (alias refused, `localhost` swapped for the
  family's literal, any non-loopback target refused before the overlapped call, and the SSRF connect
  check on a connect, which acts only inside a guarded fetch, never on the event-loop thread today). The proactor itself is kept:
  no switch to a selector loop. If that class cannot be resolved on Windows (renamed, a method gone, or
  `asyncio.windows_events` failing to import), the guard refuses to arm and says so in an error-level log
  line, and the serving gate (R644) then refuses every request, rather than arming with that hole (R648). **Residual, Windows named pipes:** `loop.create_pipe_connection` with a
  remote UNC name (`\\host\pipe\x`) goes through `IocpProactor.connect_pipe` to `CreateFile`, and
  the Windows redirector reaches that host over SMB beside any socket, the same class as opening a
  `\\host\share` file; nothing in-tree opens a pipe. Any **non-loopback** target
  handed to a patched point raises `AirplaneModeError` **before** a real socket is opened, so a
  missed call site, third-party library, or DNS prefetch that goes through those points cannot
  egress; what does not go through them is the residual list above and in this section. Loopback (127/8, ::1, `localhost`)
  and AF_UNIX (and AF_NETLINK, above) always pass through (the app's own server, a loopback Ollama, the file DB).
  It is transparent while online. `OO_AIRPLANE_SOCKET_GUARD=0` disables the backstop; the
  per-call refusals remain as the friendly layer above it. App boot makes zero network calls.
- **The same patch layer carries a second, independent gate: the connect-time SSRF check**
  (`src/ingest/ssrf_guard.py`, 2026-09-07). It is inert except inside an `EthicalFetcher`
  request on the thread making it, where it refuses any non-public address the request
  resolves to or connects to — closing the window between the pre-fetch check's `getaddrinfo`
  and the one `requests` performs at connect time. One patch layer, two gates, so a call site
  cannot meet one and miss the other; each has its own opt-out
  (`OO_SSRF_CONNECT_GUARD=0` here), and neither flag disables the other. **Stated limit:** it
  cannot see a PROXIED destination. In protected mode the proxy resolves every target,
  whatever proxy address was typed, so the only address this process resolves or connects to
  is the proxy's own. What is judged here is the host's text, before anything is sent: a
  non-public address, an address in a legacy numeric spelling (`127.1`, `2130706433`) and a
  local-only name (`localhost`, `*.local`, `*.localdomain` (4 and 6 too), `*.internal`, `*.home.arpa`,
  `*.lan`, `*.home`, `*.corp`, `*.intranet`, `*.private`, `fritz.box`, a name with no dot) are
  refused. That list holds common local names, not every name a network can use. A public-looking name that ANSWERS with a private address is
  not caught here, because learning that would take the lookup protected mode must not make:
  the proxy decides. Tor refuses such an address by default; another proxy, above all one on
  your own machine or network, may connect to it.
- **A resolver blip on a Wikimedia name gets the last good answer, behind both gates**
  (`src/ingest/dns_stale.py`, 2026-11-16, field test row 72). Only inside the same patched
  `getaddrinfo`, only for `wikipedia.org`, `wikimedia.org` and `wikidata.org` names, only when
  the resolver fails with `EAI_AGAIN`, and only with an answer received in the last 10 minutes.
  The resolver is always asked first. The airplane refusal runs before it, and the remembered
  answer meets the SSRF answer check and the connect-time check exactly like a fresh one.
  Only an all-public answer is kept. An answer is handed back only on the same network it was
  received on, judged by this machine's own interface addresses from the kernel's tables, and
  the memory is emptied whenever airplane mode engages. **Stated limit:** `EAI_AGAIN` is also
  what a resolver's SERVFAIL or REFUSED becomes, so a DNS-level block of these names that starts
  on the same network is ridden over for at most 10 minutes after the last good answer, and then
  honoured. It is held in memory only and capped at 64 entries. `OO_DNS_STALE=0` turns it off.

## Data integrity / chain of custody

- Stored items carry provenance (source, original URL, canonical URL, content hash,
  fetch time).
- Evidence bundles are **Merkle-rooted (domain-separated) + Ed25519-signed**. Verify
  with `scripts/verify_evidence.py <bundle.json> [signer_public_key]` — pass the
  signer's key to prove *provenance*, not just integrity. Verification needs nothing
  but the bundle + key (no DB, no trust in this tool).
- Every reader that checks a signature over JSON (evidence bundle, custody log export, annotation bundle, claim trail
  bundle, the manifests of a backup) refuses a document that gives the same field twice, at any depth, so that its
  content is the same for every reader (`src/utils/unique_json.py`, row 1489). In the parts no signature covers, one
  field in two letter cases is refused too. The app's own page sends the file's text, never its own reading of it.
- An append-only, hash-chained, **signed custody log** (`src/custody/`) records
  ongoing actions on an item; verify offline with `scripts/verify_custody.py`, which fails closed on an empty bundle, a record cut short, a change of signing key with no key-rotation record, and a bundle whose entries do not match the head its export signs (count, last entry, and a digest of every entry hash, so an entry swapped, added or removed anywhere in a bundle is refused: bundle format 2, R714). An older-format bundle, whose head commits only to its count and last entry, still verifies but is reported as the weaker format, never as equal (the CLI exits 3, not 0): in a one-item bundle any entry but the last could be swapped for another signed by the same key; a whole-log bundle's links still cover each entry. The format is read from the signed head only. Existing bundles are never re-signed; export again for the full check. A tail re-signed with a second key is refused as a key change. A bundle re-signed whole by someone else passes the tool: compare the printed signer key with one you already know, since that comparison, not the tool, is what catches it. A change of signing key is followed only through a key-rotation record: endorsed by the old key, it passes; unendorsed (the old key was gone), it is refused unless accepted on the record's word, by name. With `--pin` across a rotation, each stretch of the chain is pinned to the identity that introduced it: its Ed25519 key, and its ML-DSA key where a signature carries one. Since 0.5.1 a key-rotation record names the whole previous identity, the post-quantum half too, and is written when only that half changes. Turning post-quantum signing ON passes on the Ed25519 key's word (nothing earlier is weakened). Dropping or replacing the ML-DSA half needs the previous identity's endorsement, both halves: turning post-quantum signing OFF gets it when the post-quantum library is installed, since the ML-DSA key is still in the folder (without the library the record is unendorsed), while a re-created ML-DSA key is an unendorsed rotation, refused unless accepted by name -- someone able to forge the Ed25519 key alone could write exactly that record. The checker follows the ML-DSA key each identity has SHOWN: once an entry signed with both halves shows it, an entry under the same Ed25519 key signed with the Ed25519 half alone or with another ML-DSA key, with no record, is a change of the post-quantum key with no record -- someone holding the Ed25519 key alone can sign exactly that. Before a 0.5.1 record it is refused unless accepted by name (`--accept-unendorsed-rotation`; turning post-quantum signing off before 0.5.1 left this mark), after one an exported bundle always refuses it, and the in-app check on the operator's own store names it. An endorsement must carry the previous ML-DSA key, and the bundle's own evidence must agree with the record: the ML-DSA key the entries before it showed must be the previous one it names, and each such record must leave the identity the record before it introduced, and be signed with the one it introduces. A record written before 0.5.1 names no ML-DSA key; if its endorsement lacks the ML-DSA key the entries before it showed, it counts as unendorsed. A one-item bundle sees only its item's entries, so it can refuse an honest log the whole-log export verifies; its refusal says so. Where nothing in a bundle before a record shows the previous post-quantum key, the record's word is all there is, and its note says so. Once a log holds a 0.5.1 record, a later record that does not name the previous ML-DSA key is refused. Under `--pin`, a stretch such a record introduced is held to exactly its identity. In every mode, the bundle's printed signer must be the identity its head was signed with, both halves, so a head stripped of its post-quantum half under a signer that names one is refused; and the bundle's unsigned top-level `log_version`, `entry_count` and `bundle_format` must agree with its signed head (the checker prints the head's). The signer must also name the ML-DSA key the bundle's last entries show: a hybrid bundle whose head was re-signed with the Ed25519 key alone, under a signer that drops that key (which is also how such a key holder would cut entries off its end), is refused; before any 0.5.1 record it passes only with `--accept-unendorsed-rotation` (exit 4), since a one-item bundle of an item last touched before post-quantum signing was turned off reads the same. In the app's verdict, an entry signed with the Ed25519 half alone is called this installation's, when its identity has an ML-DSA half, only where a later entry of the same stretch of a whole-log bundle is signed with both halves (or before a record that adds the post-quantum half): someone holding the Ed25519 key alone signs exactly such entries, so in a one-item bundle the entries an item got before post-quantum signing was turned on before 0.5.1 read as not this installation's (the whole-log export shows them as its own). An identity under this installation's Ed25519 key with an ML-DSA key it does not hold is never called its own. The app's verdict holds a bundle to this installation's identity as it signs now: with post-quantum signing on, both halves, whatever post-quantum-off record an older copy of the log carries; with it off, the Ed25519 key for what it signs now and the ML-DSA key still in its keys folder for what it signed with both halves (without the post-quantum library that key cannot be read, and such entries read as not this installation's). An unreadable settings store holds the verdict to both halves, and with post-quantum signing on and its library missing the verdict says this installation's keys cannot be read rather than hold a bundle to the Ed25519 key alone. Turning post-quantum signing on or off (endorsed by the previous identity) keeps the operator's own bundles theirs, one-item ones included, and a bundle exported before turning it off stays theirs too. A bundle exported before post-quantum signing was turned ON reads as not this installation's afterwards: its entries carry the Ed25519 half alone and nothing in it shows they came before the change, which is exactly what someone holding the Ed25519 key alone could sign; export again for the full answer. An entry signed with the Ed25519 half alone before any entry of its identity showed an ML-DSA key is accepted (a log that never used post-quantum signing looks like that). With post-quantum signing on and the post-quantum library missing, the log signs nothing (an entry on ingest stays owed, the routes answer 503) rather than write Ed25519-only entries or a record nobody chose; turning post-quantum signing off on such a machine is recorded unendorsed. Logs and bundles written before 0.5.1 verify as before, with one deliberate change: a log whose post-quantum signing was turned off before 0.5.1 (entries signed with both halves, then with the Ed25519 half alone, no record) now needs `--accept-unendorsed-rotation`, because a forger holding the Ed25519 key alone writes the same. A bundle verified only by accepting such a change exits 4 and its VERIFIED line says the change was unendorsed (R716): never a plain verified. A checker older than 0.5.1 refuses a record that changes only the ML-DSA half: it fails closed. Running an older version after 0.5.1 and changing the post-quantum key there leaves a change with no record after one that has it, which `--pin` then refuses for good: say so in the bundle you hand over. Key-rotation records are written only by the log itself, never through `POST /api/custody/log`; an export made after a key change and before anything new was logged writes the record first. A verified bundle that crosses a rotation lists its line of keys, first to last: an endorsement proves only that the old key's holder approved the change (anyone who took the old key can endorse a key of their own), and only to a reader who already knows one of those keys, and with `--accept-unendorsed-rotation` even `--pin` proves nothing unless the LAST key is already known, since a cut log re-signed by someone else carries exactly such a record. The in-app chain check follows the key through the same records; on the operator's own store it accepts an unendorsed rotation on its word and a key change with no record (all a log written before 0.5.1 can show, and it can never gain the record), naming each, while an exported bundle with such a change stays refused. A signer whose identity differs from the one the last record introduced is refused under `--pin`. It cannot see a cut made before export.
  Signatures are **hybrid Ed25519 + post-quantum ML-DSA** when the `pqc` extra is
  installed (honestly labelled `ed25519` otherwise; a signature labelled hybrid
  must verify in *both* components). Under `--pin`, a signature
  stripped to its Ed25519 half is refused on the head and in every stretch a 0.5.1
  key-rotation record introduced; it is still accepted in a stretch no such record
  covers, so that a log whose signer gained the post-quantum half before 0.5.1 still
  verifies (see the custody item above). Independent time comes from
  **OpenTimestamps** (Bitcoin-anchored); a self-asserted local time is the offline
  default. See `docs/USER_MANUAL.md` for the full model and its limits.
- **Configurable from the UI:** post-quantum signing, anchoring mode
  (local vs OpenTimestamps), and auto-logging on ingest are operator-controlled at
  runtime from the **Chain of custody** panel (or `GET/PUT /api/custody/settings`),
  persisted to `custody_settings.json`. A toggle is a *request*: the UI and API always
  surface the **effective** state, so post-quantum / OpenTimestamps can never appear
  "on" when the supporting extra is not installed.
- **Privacy caveat:** anchoring to a public blockchain is permanent publication and
  can deanonymise; it is opt-in, defaults to the offline local provider, and is
  documented with a warning. Custody auto-logging on ingest is off by default
  (defaulting to the legacy `OO_CUSTODY_ON_INGEST=1` flag until a UI preference is saved).

## Hardening already in place

*(Current state, re-derived from the tree on 2026-09-07 — the 2026-06 audit report further
down is a RECORD of that date and carries its own disposition table.)*

- **Injection sinks.** Parameterized DB access only (no string-built SQL on the live path);
  FTS5 `MATCH` is fully bound, and an injection-style search returns 400 or an empty match,
  never a 500. `bleach` allowlist for any HTML; `bcrypt` required for hashing (no silent
  fallback). No `eval`/`exec`/`pickle`/`yaml.load` sinks, asserted by a repo invariant.
  Other people's XML (sitemaps, law texts, OpenStreetMap change files, PubMed files, Wikipedia dumps) is read
  in one place, `src/xml_read.py`: `defusedxml` refuses entities and outside files, and a file past the reader's
  limits (what it may declare, its names, its depth, the length of one tag) is refused. Change files, PubMed files and dumps
  are read as a stream, one record of at most 16 MiB held at a time. Feeds are read in a process of their own.
- **Ingested URLs.** `sanitize_url` strips whitespace before the scheme check, and
  `safe_href` allowlists http(s) before any ingested URL is rendered as a link, so a
  `javascript:` URL in a feed is inert text. Both catch `ValueError` only — an unexpected
  exception reaches the caller instead of becoming an empty string that reads as "unsafe".
- **The fetch path.** Robots fail-closed, per-host rate limits, an honest bot User-Agent,
  bounded redirects re-validated per hop on the page *and* robots fetches, a declared
  `Content-Length` refused up front, and the streamed body aborted mid-read once it exceeds
  the cap (so a gzip bomb never materialises). A robots.txt is read up to 1 MiB, inflated, and for at most 60 seconds
  once the host has answered; one past either, damaged, cut short, holding what no text file holds, or with more rules than the app applies is
  not used in part: nothing on that host is fetched until it is asked again, with the ordinary back-off. An address of more
  than 8,192 characters, written out in full, is not checked against the rules, and not fetched. The time a host
  takes over its response headers is bounded per read by the request timeout, not as a whole; so is the whole answer through a
  proxy that is itself reached over TLS. On Windows a host that goes silent during its answer can add one such timeout (30
  seconds by default) to the 60 seconds, and to a Stop. SSRF is checked twice: the target is resolved
  and validated before the fetch, and — since 2026-09-07 — every address the request actually
  resolves or connects to is validated as it happens, closing the DNS-rebinding window
  between the two (`src/ingest/ssrf_guard.py`). In protected mode the proxy resolves the name,
  so the host's text is judged instead, as stated above.
- **Untrusted PDFs** (row 1276, R1125). Every PDF's text layer (imported files, tracked law
  pages fetched without a click, the IPCC summaries) is read in a separate process
  (`src/ingest/pdf_child.py`, run with `python -I -S`, so it sees the standard library and the
  app's own pypdf, which it checks it loaded) that gets the document on stdin, an
  environment holding only what an interpreter needs (no key, no setting, no proxy), its own
  temporary directory (removed afterwards), and no database handle. Before pypdf is imported
  the `socket` module's constructors, lookups and connects are replaced by refusals, and so
  are `subprocess` and `os.system` (pypdf is also told it has no `jbig2dec`): a guard against
  accidental egress or a decoder outliving the child, not a sandbox, since pypdf has no
  network code. The parent kills the child and its process group at a wall-clock deadline on
  every system (`OO_PDF_MAX_SECONDS`, default 120, plus 5 s), the child also has a CPU-time
  limit on Linux and macOS, and the parent stops reading its output past a fixed size and checks the report's
  shape; the child stops between pages at its page and character budgets
  (`OO_PDF_MAX_PAGES` 5,000, `OO_PDF_MAX_CHARS` 4,000,000; raise the latter for a tracked
  law longer than that). At most two readers run at once and others wait their turn: each hostile
  file can hold one of the two slots for about two minutes, delaying law tracking and imports.
  Memory is capped at `OO_PDF_MAX_MEMORY_MB` (default 1024) by `setrlimit` on Linux and by a
  job object on Windows (`src/ingest/child_job.py`; in a virtual environment the base
  interpreter is started directly, so the job holds the process that parses); **macOS does
  not enforce the cap, so there the time limit is the only bound.** A document stopped by any
  budget, or with a page pypdf refused under its own limits (including a form it could not
  decode and only logged), is refused with a named reason, and one with pages pypdf reports
  it could not read is refused with how many: neither is stored, and OCR is not tried on it.
  A tracked law then keeps its last good revision if it has one, makes no new revision or
  diff, and shows that its latest fetch was not fully read, and when (R1126). A reader that
  ends without a report for any reason other than its own CPU-time limit is named as having
  stopped unexpectedly, never as one of these limits. pypdf does not report every
  loss: a content stream truncated inside its compression is decoded up to the cut without a
  warning, so such a page can still be stored short. **The OCR fallback is the exception:** with the optional `[ocr]` extra, an imported PDF
  with no usable text layer is rendered by pypdfium2 in the app's own process, outside these
  budgets (law tracking and the IPCC fetch never use OCR).
- **Feeds** (rows 1339 and 1341). The app's own process never parses an RSS or Atom feed. Its text goes over a
  pipe to a separate process (`src/ingest/feed_child.py`, run with `python -I -S`), which sees the
  standard library and the folder feedparser is installed in (the installed packages), an environment holding only what an interpreter needs (no key, no
  setting, no proxy), and no database handle. Once its modules are loaded
  it refuses connections, name lookups, programs and opening any file but a Python module: a
  guard against accidents, not a sandbox. Only each entry's link and dates come back, for the first 20,000 entries at most; their size is bounded, every
  field is checked, and a link over 8,192 characters is dropped. The app holds the limits from its side on every system: a wall clock
  (15 s plus 4.5 s per million characters, so at most about a minute; `OO_FEED_MAX_SECONDS` lowers it) and the memory in
  use, looked at twenty times a second (`OO_FEED_MAX_MEMORY_MB`, default 768). Linux (a resource limit)
  and Windows (a job object) hold the memory limit as well; on macOS only the app's own look does, and
  it does not see memory the system has compressed. At most two such processes run at once and others wait their turn. One
  serves many feeds, is replaced after a limit, an error, 500 feeds or 50 million characters, and ends after a minute
  without work, when the app closes or is killed, and at once on Stop, airplane mode or the panic wipe. A feed that
  could not be read is a failed check: it is backed off like any other (unless the reader itself could not be started), Coverage says so in its own words, and
  the source keeps its standing.
- **Law diffs** (row 1278) **and version diffs** (row 1280). Comparing two versions of a
  tracked law or a watched Wikipedia page (both fetched without a click; anyone can edit a
  Wikipedia page), and the law and wiki compare view, are bounded in time: shared leading and
  trailing lines are set aside, the rest is cut at lines that occur once in each version, and
  the changed parts are aligned directly when an upper estimate of the matcher's work, summed
  over them, is at most 10,000,000 line steps, and otherwise by a matcher charged before each
  of its searches with an upper bound of that search's steps and stopped at 3,000,000
  (`src/versioned/diff_bound.py`). Lines that fill more than 1% of a long text are judged once
  for the whole text, as difflib does. The slowest shapes found took about 0.45 s of CPU, about
  0.65 s for a law of about 10 MB in very long lines (comparing two lines costs more the longer
  they are), and up to about twice that in the compare view, which aligns as the stored diffs
  do and then aligns each replaced block again from a second budget, showing a block it could
  not refine line by line when it was rewritten in place and otherwise as removed then added
  (`refined_opcodes`); the work around the matcher is linear but not free, so a
  text of a million lines still takes seconds (a law of about 10 MB edited on most of its lines
  took about 1.1 to 1.5 s, almost all of it outside the matcher); a law diff with more than 100,000
  changed parts between anchors, more than 20,000 of them needing the matcher, or more than 700,000 lines between its first and last change,
  is counted without aligning. Past the bound a law diff is counted (linear)
  under notes that say so and that moved passages are not shown, and a page change or a
  comparison is recorded or shown as too large to compare, never approximated. The bound is
  measured, not proven: a shape slower than those found is possible.
- **The local API.** A state-changing request whose `Origin` (or `Referer`, when no `Origin` is
  sent) does not name this server is refused (403): it must carry the same hostname and the same
  port as the `Host` header, so another web app on a different loopback port is cross-origin
  too. The hostname must EQUAL the `Host` header's, not merely be a loopback name, so a page
  loaded from `127.0.0.1` cannot post to a server addressed as `localhost` (a browser's `Origin`
  and `Host` come from the same URL, so real use is unaffected). Behind a reverse proxy that
  terminates TLS the effective ports must still agree: besides `OO_ALLOWED_HOSTS` naming the public
  hostname, the proxy must forward `Host` and `X-Forwarded-Proto` (uvicorn applies the scheme from
  `127.0.0.1` and `::1` only, `FORWARDED_ALLOW_IPS` widens that), and a proxy that hides the scheme
  is refused (403). A `Host` header that does not name this loopback API is refused (421, a
  DNS-rebinding guard); `OO_ALLOWED_HOSTS` (comma-separated hostnames, no port; an IPv6 literal is written with its brackets, as `[fe80::1]`) is the escape
  hatch for serving the app under another name and widens both checks; every response (other than the Swagger/ReDoc pages that `OO_API_DOCS=1` brings back)
  that reaches the header step carries `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a `default-src 'self'` CSP with
  `frame-ancestors 'none'`. The exceptions are the Origin check's own 403 and, since row 1078, the action-token check's 403 (short JSON
  bodies), which are returned before the header step and carry none of them (the Origin 403 measured 27 Oct, audit 0.5.0 read of the origin
  ratchet; the token 403 since row 1078, December 2026). CORS ships `allow_credentials=False`.
- **What stands between a cross-site page and a state-changing request (stated 2026-10-26, audit 0.5.0
  item 35).** Three layers, in the order a request meets them. (1) The `Origin` / `Referer` check
  above is the outermost of the three, so it runs before the `Host` guard: a foreign host or port, or an `Origin: null`, is
  refused (403) before the `Host` guard is reached. It is not the first middleware a request meets: the lock gate (a locked store answers 503
  before any Origin check, measured on 312 of 317 operations), the request monitor and GZip sit outside it (stack read from `app.user_middleware`, 27 Oct). A state-changing request that
  carries neither header passes this check, which is what a command-line client sends; since row 1078 (0.7) it then meets
  (1b), the action-token check in the same middleware: every `POST`, `PUT`, `PATCH` and `DELETE` without the per-start
  token is refused (403), whatever headers it carries (see the row 1078 bullet below). (2) The `Host` allow-set refuses
  a DNS-rebinding name (421); for a `GET` it is the only stop of the three. (3) For a route that REQUIRES a JSON body, FastAPI answers 422 to a body
  that is not typed as JSON: `text/plain`, form and multipart bodies have been refused since long
  before the floor (only `application/json` and `+json` are parsed as JSON), and `strict_content_type`
  (on by default since 0.132.0; `pyproject.toml` floors fastapi at 0.133.0, the first release that
  resolves with this app's starlette floor; registry entry `fastapi-strict-content-type`) adds the
  one case they let through, a body with NO Content-Type, which a `fetch` given a Blob can send
  without a preflight. Layer 3 is a property of the installed dependency, pinned by
  `tests/test_security_hardening.py`; the lock pins 0.138.0, and an install that resolves live gets
  the newest release. **Layer 3 covers about half of the state-changing routes:** of 317 `POST`,
  `PUT`, `PATCH` and `DELETE` operations in the OpenAPI schema on 2026-10-26, 148 take no body and 11
  an optional one (measured the same day: a `text/plain` body sent to `POST /api/geo/downloads/pause?key=zz`
  or to `POST /api/ai/detect-language` reaches the handler and answers 200), and six API modules
  read a raw body, form or upload (`commodity`, `verification`, `claims`, `source_io`,
  `diagnostics/qualification_merge`, `ingestion`); on all of those only layers 1, 1b and 2 stand.
  **What none of them covers:** a `GET` route with a side effect (before row 1078, also a state-changing request
  from a browser that sends no `Origin` and no `Referer`, legacy only; the token check now refuses that). The known side-effect `GET`s are closed by one dependency,
  `refuse_cross_site_get` (`src/api/cross_site.py`: Host, then `Sec-Fetch-Site`, then `Origin` /
  `Referer` judged by the middleware's own `_foreign_origin`, so default ports are normalised):
  the Thorough-build estimate (`/all-job/estimate`), the Field data sample walk (`/source-samples`), and the three downloads that append to the
  diagnostics run log (`/all-job/download`, `/all-job/volumes/{name}`, `/keywords/parts/{set_id}/{name}`),
  answer a foreign page 403 before their handler runs. The reads that reach the network and the annotation export are not
  `GET`s at all since R694 (R278's proposal adopted): `POST /api/hazards`, `POST /api/monitoring/health`,
  `POST /api/wiki/dumps/probe` and `/sizes`, `POST /api/geo/downloads/size` (which also refuses without `consent=true` (400)
  and under the kill switch (409) before any socket is opened) and `POST /api/annotations/export` and `POST /api/custody/export` (signing the bundle creates
  the signing key the first time; the custody reads, settings, an item's entries and verify, open only what exists and never
  make a key or the log), and the heavy diagnostics: `performance`, the benchmarks, `llm-bench`,
  `llm-throughput`, `rollup-benchmark`, `/all`, `/debug-bundle`, `recursive-loop` and every self-test, `/api/signals/fdr-selftest`
  included, and `/windows-locks` (two PowerShell reads of up to 20 s each on Windows, row 142) (their buttons post and save the answer as a file). A `GET` there is answered 405 before any handler runs, and the `POST` sits
  behind layer 1 like every other state-changing route (`tests/test_get_cross_site_refusal.py::MOVED_TO_POST`).
  `/api/database/backup` has its own guard (`_refuse_cross_site` in
  `src/api/database.py`) with the same checks, judging Origin through the same `_foreign_origin`. The stated limit of both is a browser that sends none of the three
  (Firefox before 90, Safari before 16.4, an `OO_ALLOWED_HOSTS` name over plain HTTP): that request is
  served, and the page still cannot read the answer. For `/api/database/backup` the limit now covers loopback names
  only (R445): on any other name a request that sends none of the three is refused (403) unless it carries
  `X-OO-Download: 1`, a header a caller that is not a page adds (`curl -H`) and a no-cors `<img>` cannot. The rule reads the
  `Host` the app RECEIVES: a plain-HTTP proxy that rewrites `Host` to a loopback name puts its callers under the loopback
  rule above. Behind a TLS-terminating proxy the app must see
  `https` (the proxy forwards `X-Forwarded-Proto` from loopback) or the proxy must put the port in `Host`, or an
  `Origin: https://NAME` is judged as port 443 against a Host read as port 80 and refused, as it already is on a POST.
  Making these routes `POST` is a proposal. A
  `Sec-Fetch-Site` check in the MIDDLEWARE for every state-changing request is not built, because
  nothing has found a request that passes layers 1 and 2 and should not.
- **At rest.** The data dir is created `0700` (best-effort, POSIX-only) so another local user
  cannot read the corpus, signing keys or custody log; signing keys are `0600`. On a store with a
  passphrase held (`OO_KEY_PASSPHRASE`, else the database passphrase) every signing key is **wrapped
  under it**, so a copied data folder does not let its holder sign as this install: the Ed25519 keys
  of the custody log, of annotation bundles and of evidence bundles with scrypt (N = 2^15) and
  AES-256-GCM, as the ML-DSA key always was (a wrong guess measured about 85 ms and 32 MiB here,
  against 170 ms for the database: half in time, memory-hard where its PBKDF2 is not). A key written
  before 0.6, in the clear or as a PKCS8 PEM (whose key derivation was 2048 rounds of PBKDF2-HMAC-SHA256,
  about 0.3 ms a guess, the cheapest test of a guess at the passphrase), is wrapped in place the first
  time it is loaded under a passphrase, the same key, read back and compared before it replaces
  anything; so is an ML-DSA key pair written in the clear before the passphrase existed. When that
  cannot be done (a read-only folder) the key keeps working and its protection is reported as what
  the file really holds (`plaintext-0600`, or `pkcs8-pbkdf2`), never as the wrap.
  A new key, Ed25519 or ML-DSA, is created with mode `0600` from its first byte (POSIX) and made
  once: two first callers end with one key. Loading a signer under a passphrase now costs one scrypt for its Ed25519
  key, about 79 ms and 32 MiB measured here, where the PKCS8 key cost 0.3 ms (two on a build with the
  post-quantum library, which already paid one for the ML-DSA key). Derivations run at most one per core
  at a time: fifty signers built at once, as a collection pass does, peaked at +129 MiB instead of
  +1.3 GiB, in about the same wall time. A process killed while creating a
  key can leave a private copy under `keys/.pending/`, which backups do not list; the first wrap of a
  plaintext key removes the leftover that is a second name for it. **Stated limit:** an ML-DSA key
  file is wrapped only when a signer loads it, so one left in the clear by an earlier run stays in the
  clear while post-quantum signing is off or the library is missing, and `key_protection`, which
  describes the keys in use, does not name it. A store with no passphrase keeps its keys `0600` in the
  clear. A wrapped key that cannot be opened (the store is locked, or a backup restored from another
  install brought that install's key under its passphrase) is refused with the cause and never
  replaced, and a backup, which signs its manifest with the evidence key, is refused with it; there
  is no recovery for a lost
  passphrase. Full at-rest encryption remains the host's job (Qubes/LUKS) — this bounds a shared
  host, not a seized one.
- **Exported data.** CSV cells beginning `= + - @` or a control character are neutralised
  before export (spreadsheet formula injection).

## At-risk-user safety (Settings → Advanced → Safety, and → Uninstall & wipe)

For journalists working under pressure. Each tool states its honest limit — we never
imply a protection we cannot deliver.

- **Encrypted backup/restore** (`src/safety/crypto.py`, `backup.py`): a passphrase-derived
  AES-256-GCM key (scrypt KDF, per-file salt + nonce) over a live SQLite snapshot. The same
  audited primitives used elsewhere — no bespoke crypto. A wrong passphrase or any tampering
  fails *loudly* (`EncryptionError`); a correctly-decrypted but non-Open-Omniscience payload
  is refused before it can overwrite the corpus.
- **Every state-changing method carries the per-start action token (row 1078, R1037; 0.7).** Every `POST`, `PUT`, `PATCH`
  and `DELETE`, on every route, must carry the `X-OO-Action-Token` header holding the token this run of the app made at start
  (`src/api/action_token.py`), or it is refused with 403 before any route runs (`src/api/main.py::csrf_and_security_headers`,
  one check for every path, with no exemption list). The gates outside it answer first and are not changed by it: a locked
  store answers 503 before this check (except on the routes the lock screen needs, which then meet it), and the server's
  opening and serving gates refuse on their own terms; the `Host` guard runs after this check, so a write to a foreign host
  name without the token meets the 403 first. Before this, a request with no `Origin` and no `Referer` passed on that
  alone, and a page the user merely visits can send one (a no-cors request, or a navigation that drops the header), so it could
  change settings or start work. Such a page cannot read the token: `GET /api/legal/action-token` and `GET /api/legal/documents` refuse a request from
  another site or origin (`src/api/cross_site.py::refuse_cross_site_get`: `Sec-Fetch-Site`, then `Origin` or `Referer`, with its
  stated limit for old browsers that send none, whose page still cannot read the answer), and the CORS policy would leave the
  answer unreadable besides (it lets only the origins in `ALLOWED_ORIGINS` read answers, by default this server's own on port
  8000; an origin added there could read the token, so add only one you trust as much as the app's own page); nor can it send the token's custom header, which forces a preflight the policy refuses. The
  app's own pages add the token through `/static/oo-token.js`, loaded first on every page that runs a script; the terminal panel
  reads it the same way. A program on this computer reads it first (`docs/QUICKSTART.md` shows the shell line) and must read it
  again after the app restarts. The limit: a local program that is not a browser can read it, which this check does not claim
  to stop. The token is handed out only in the body of those two `GET` answers and sent only in the header, never in a URL;
  it is not logged or written to a diagnostics bundle.
  `tests/test_action_token_every_route_row1078.py` sends every state-changing route a request without it, so a new route is
  covered the day it is added.
- **The waiting page's Quit is accepted only from that page (row 1120; 0.7).** When the data folder's drive is not connected,
  the app does not start its API: a small separate server (`src/safety/data_volume.py::wait_for_volume`) serves a waiting page
  with a Quit button on the app's address, and the app's own CSRF and token checks do not see it. Its `POST /quit` ends the
  process, so it is accepted only when the `Host` names that server (its own address and port; another loopback name on a
  loopback bind; on a wildcard bind such as `OO_HOST=0.0.0.0`, a loopback name or an IP address, never a DNS name; on any
  bind, a name listed in `OO_ALLOWED_HOSTS`, but only on the bound port over plain http, where the app's own `Host` guard
  ignores the port), an `Origin`
  is sent and equals that server, and the form's hidden value, made fresh at each start, matches. The page and its status are
  served only to the same host names, so a site that points a name of its own at this address reads neither. Before (up to
  0.6.0), any page the user visited could make the waiting process exit; nothing was read or changed. Every other request to
  that server only reads the page or a status. The limit: a program on this computer, a browser extension allowed on this
  address, or, on a wildcard bind, any device that can reach it can read the page and send the same request; this stops other
  web pages.
- **A locked app can be wiped without its passphrase (row 1034, R1032; 0.7).** `POST /api/safety/panic`,
  `POST /api/safety/uninstall`, `POST /api/legal/decline` and, after a wipe in the same process, `POST /api/safety/secure-erase` (row 1627) answer while the store is locked (exact paths in
  `src/api/unlock.py:ALLOWED_EXACT_WHILE_LOCKED`; the uninstall's plan preview stays behind the lock, since it names folders),
  and the unlock screen offers the panic wipe and the uninstall with the same confirmations as inside the app. Why: a panic
  wipe is for the moment the operator cannot or must not unlock, and the at-rest threat model already grants that anyone at the
  machine can delete the files. The limit: anyone who can drive this machine's browser while the server runs can wipe the
  install without the passphrase. After a wipe in the same process `POST /api/system/shutdown` answers too (it is refused while a wipe or an overwrite runs, as the uninstall and the decline are). The four above are accepted only from the app's own page, locked or not
  (`src/api/action_token.py`): an `Origin` that names this server must be SENT (a client that sends none is refused, where
  other state-changing calls need only the token, above) and the `X-OO-Action-Token` header must hold a token made fresh at each start and
  handed out only by `GET /api/legal/action-token` (and the first-launch documents payload). A page on another origin cannot
  pass the Origin check, and its custom header forces a preflight the CORS policy refuses; a local non-browser program can
  forge both, which this check does not claim to stop (it can delete the files directly). The token travels only in a header,
  never in a URL; it is not logged or written to a diagnostics bundle. A wipe run while locked uses the same erase and verdict
  rules as an unlocked one: with no key opened in this process the main database is called encrypted only from evidence the
  erase can read without the key, otherwise "could not be confirmed as encrypted" and overwritten as one that may be plaintext.
  The lock screen reads the erase report by the same rule as the app's panel: it says "crypto-erased" and "starts as a new
  install" only when every check the app counts is clean, and otherwise says that not everything could be confirmed erased.
  The answers of a wipe run while locked name folder paths (the data and app folders it removed or left); they go only to the
  page that sent the request, and by then that wipe has already run.
- **The terminal erase uses the folder the app uses (0.7).** `open-omniscience panic` reads the data folder recorded for the install
  (`src/launch_env.py`), as every start does. Up to 0.6.0 it used the default folder unless `OO_DATA_DIR` was set in the terminal, so on an
  install with a recorded folder it left the library. With a library in each of two folders it asks which, or erases both with `--both`; when
  one folder is inside the other it does not offer the outer one alone. It erases no other folder than those two, or the one
  `OO_DATA_DIR` names. Exit status: 0 erased, and no library, key, note or other store of this install was found left in either folder; 1 the data drive went away
  during the erase; 2 nothing or not everything was erased, because the folder is not known, its drive is not there, no folder was chosen,
  nobody confirmed, or it was stopped; 3 nothing was found, something of this install was left (which it names), or the erase may be
  incomplete (it says why; that it could not check whether another program had the database open is said, and does not change the status).
  The erase and the uninstall inside the app reach only the folder in use, with everything of the app inside it; the notice about a second
  folder says so. The uninstall names and keeps the second folder when it is inside the app folder, or names it as erased when it is inside
  the data folder being wiped. A start from `scripts/launch.sh` opens the recorded folder and does not mention a library left in the default
  one. When `oo.env` cannot be read exactly and `OO_DATA_DIR` names another folder, the uninstall does not know the recorded one.
- **An uninstall and a link in the data folder (row 1652, `src/safety/uninstall_links.py`).** What a link under one of the names the app uses
  there (a database, a key, a folder) leads to inside the app folder or its `.venv` is never deleted with them, in any mode, and is named
  before the confirm, in the answer and in the log. A Secure uninstall leaves it as it is and says that it stays. When such a link
  cannot be followed in time, the app folder and its `.venv` stay whole, with that reason. **Limits:** the two install scripts do not look for such a file inside `.venv`; a link two or
  more folders down in the data folder, or in a folder such a link leads to, is not looked for (a copy `migrate-countries` kept that is itself a link is); a link that does not answer and names a
  place outside the app folder is taken to lead there.
- **Panic wipe** (`src/safety/panic.py`, under **Advanced → Uninstall & wipe** — kept in a
  section of its own, apart from the tools above, because it cannot be undone):
  best-effort overwrite-then-delete of the whole data dir, requiring an explicit confirmation. **The app's log folder too
  (row 1238, R1112; 0.7):** `audit/`, in the install folder and so outside the data dir (`OO_AUDIT_DIR` moves it, for the logs and the
  wipe alike, and the wipe then also erases the install folder's own `audit/`, where earlier versions wrote, in the same way and in
  the same report, by full path, said even when the first folder was not erased; `OO_AUDIT_EARLIER_DIR`, a test-suite hook, names
  another folder in its place, so setting it outside the tests leaves the install folder's `audit/` to be emptied by hand): every file in it, rotated ones included, is overwritten whole and removed by the same `_track`
  as the stores and with the same limits (a link is removed and never written through; a file that also has another name is
  removed but not written; a write that fails or would bring the drive under its free-space reserve is said, there and among
  the data dir's own failure counts; all of these are named as "removed but not overwritten in full"; old blocks on
  SSD/flash/copy-on-write media are not reached, and the free-space overwrite fills only the data folder's drive, so
  not this folder's when they differ). In a git checkout's own `audit/` (`pyproject.toml`, `src/safety` and `.git` beside it; the
  `audit` entry a real folder, never a link, junction or mount point, on a volume with inode numbers, and the very folder the
  erase holds, judged by identity whatever `OO_AUDIT_DIR` says) every regular file is the app's and goes; any other folder (one `OO_AUDIT_DIR` names elsewhere, including
  a folder the checkout's `audit` links to, a source copy without `.git`, or a wheel install's `audit/` in site-packages, which other
  packages share) loses only the app's own names (a closed list, `logging_config.APP_LOG_FILES`, which every logger the app sets up must
  be on, their rotations up to `logging_config.LOG_ROTATIONS` (5), the row-1237 marker, and their lock and temp files; letter
  case is ignored on Windows and macOS, so there `API.LOG` counts as `api.log`), so another program's logs there stay unless
  they carry one of those names. Anything not erased (a subfolder, another program's file) is left by this step and named
  apart, and never counts against the erase; in a log folder inside a data dir that step 6 erases whole it is not named
  there, since step 6 takes and counts it. A log folder reached as a link (an `audit` that links elsewhere, with no
  `OO_AUDIT_DIR`) is never followed: the app's handlers writing through it are stopped and the folder is named as not erased,
  to be emptied by hand. A log folder under the data drive's path is neither read nor erased when that drive is absent, another
  one, or to be left whole, and is named as not erased. The pages, like the command line, name at most 20 entries per list, then
  how many more (the report carries every name). A folder
  that is a filesystem root or the home folder, or is or holds the data dir, is never emptied and is named as not erased
  (judged by the identity of the folder the erase holds, so letter case and links do not matter); a log folder inside the data
  dir is erased by this step like any other, since the data dir's own erase leaves it when that folder is not the app's own. It runs after the keys, the cache and the passphrase are gone and before the
  slow overwrite of the rest of the data dir; on POSIX the folder is opened once without following a link, checked to be the
  folder looked at, and walked through that handle (only the last path component is protected: a parent folder swapped for a
  link is followed, which needs write access the operator's account already has); on Windows by path, with the folder's
  identity checked before and after (a folder swapped in during the walk can lose the files this step would erase in the
  folder it replaced, every regular file in a checkout's own `audit/`, and the swap is said). The app's own log
  handlers on the folder are made inert and closed first. The report lists it, by its full path, apart from the data dir's counts: files
  overwritten and removed of files seen, and by name whatever was removed without being written in full and whatever of the
  app's is still in it when it is read again, never said to be gone (either makes the result "may be incomplete", and the closing guarantee
  is not said). The folder itself stays and the app makes its logs again at its next start. Not reached: a log another
  process (a second server, an older version still running) holds open, which keeps its handle to the removed file on POSIX
  and is named as left on Windows; a log a module of the same process first uses after the wipe, or a handler the app did not
  attach to a named logger, which starts or keeps a file; copies of the logs made before the wipe. Up to 0.6.0 the panic wipe did not reach it, and
  those logs held search and export text (row 1237). The encrypted databases
  lose their salt page first (crypto-erase; the corpus body is never rewritten, so the erase stays fast at any size),
  then their write-ahead log and rollback journal are overwritten WHOLE, because each commit that touched page 1 left a
  copy of the salt in them past their first 4 KiB (R708), and the main heads are overwritten again after that, so a
  checkpoint running meanwhile cannot carry the salt home. After the keys, the anchors and the passphrase and before the slow full rewrite, every other file under the data dir loses
  its head the same way (a -wal or -journal whole), because encrypted copies of the corpus with its salt in their first
  page live there under names no list keeps up with (pre-restore snapshots, salvage copies), so a wipe stopped before
  the full rewrite leaves none of those readable. Plaintext staging (backup members, an extracted restore, a
  reassembling archive) has no salt to lose, and an encrypted member inside an archive sits past its head: both are
  destroyed only by the full rewrite. A restore stages in a fresh private folder (`.restore-*`, `mkdtemp`, mode 0700)
  whose files are created owner-only (0600), so another local user cannot read the decrypted members or the plaintext
  copy of the incoming corpus whatever the data folder's own mode is; the boot sweep removes only a real folder of ours
  (never a link, a junction, a file or another user's folder named like one) and never follows a link inside it (R829 B).
  The incoming corpus and custody log are never kept there in plaintext (R829 A, row 410-A,
  `src/backup/staged_key.py`): an encrypted member is read in place under the passphrase that opens it, never exported,
  and a plaintext one (a zip upload, a legacy volume set, a bare database, a corpus not encrypted in its backup) is
  sealed as soon as its checks pass into a SQLCipher copy under a random 256-bit key held only in the importing
  process's memory, never written and never derived from a passphrase, and its plaintext file is unlinked (not
  overwritten: the window is the extraction and checks, and storage that remaps blocks keeps old ones either way). The key
  reaches SQLite only through the C API or a bound `ATTACH ... KEY ?` with no statement trace watching (a trace expands
  bound values into its text); a crash leaves a file nobody can read, which the boot sweep removes. Every connection opened
  on a staged file runs with `trusted_schema` off and `cell_size_check` on (the merge's connection, which attaches it,
  keeps `trusted_schema` as its own search-index triggers need it), and a schema holding a trigger, view or virtual
  table the app does not make, judged against a fixed list and never by the user's own store, is refused before any
  row is read, sealed or filtered. A name is no evidence of a body, so every trigger and view the staged copy carries
  is then dropped from the staged corpus and custody log before anything writes to them (row 432), on every path that
  writes to one (the merge, and the restore's newsletter filter, which never runs on an artifact whose hashes failed): no
  SQL a backup brings in a trigger or a view of those two files runs, and a backup made by an older build still imports.
  A trigger or view whose stored name and declared name differ is refused, as is a generated column (the app makes
  none). What the corpus's schema can still run on the merge's connection is a CHECK, a DEFAULT or an index expression,
  which can call only the pure functions that connection
  registers (the search index's text normalisers and the incoming sources' key lookup) and can load no extension. Public members (lanes, wiki dumps, maps, models) stay
  plaintext inside the private folder. A lane database's triggers are not dropped, and never fire: the lane merge only
  reads the member (every write it makes names the live lane or its temp tables, pinned by a source guard), and SQLite
  lets a trigger stored in the member fire only on a write to the member; a member holding any view is refused. The erase treats every staging file as a file with no evidence of its identity:
  its head goes in the pass above and it is rewritten in full, after the key-material pass. A folder the app cannot list is reported as not destroyed. No step writes through a link or into a FIFO, socket or device, and no symlinked folder or
  junction is entered (the app's own databases, if linked into place, are erased where they really are, and so is a
  data, keys or cache folder that is itself a link; a key file, `anchors.db`, a cache file or a
  sidecar that is itself a link is NOT destroyed: its link is removed and it is named in `overwrite_failures`); a hard-linked
  file shares its bytes with its other names, and a folder or file mounted under the data dir from another place, on
  the same disk or another, is neither entered by the walks nor removed, and is named in the result, which is then never a clean one (row 1326; until then a folder of the same disk mounted there was
  erased at its real place). The steps that erase by the app's own file names (the databases and their logs, the key files, the caches) still do, a file mounted at such a name or in a mounted `keys` or `corpus` folder included.
  On Windows such a mount shows as a junction and is taken as the link it is: no step goes through it, what is on the mounted drive
  stays, the app's own files there too, and the result names no mount. The link is removed, except one named `keys` (its keys are not destroyed,
  and the result says so), one inside a folder such as `models`, and one in a shared folder that the app does not know by name. One
  folder is the exception (row 1532, R1199): `corpus`, where library parts go (no release writes them yet) and which the app opens through such a link. When that name is a link
  (a junction, or a symbolic link), the wipe lists the folder it leads to and erases in it only this library's files: a part the
  app's record of its encrypted files names by the file's own identity, never by its name, and beside such a part its log, journal and index and
  the files its rewrite or recovery leaves. The link stays, everything else there is untouched, the result names the folder, counts the parts erased and the
  files that look like parts but were not, and is never a clean one. This look comes after the keys and the passphrase are gone. A drive that gives no answer within 2 seconds there, or
  makes no progress for 10, is left, and the folder is named as not erased (row 1613). A part of a library that is not encrypted, or one the app has not recorded, is
  not named by any record: it is left, and counted. A transaction already under way can still commit into the
  unlinked files; the wipe keeps a descriptor on each and rewrites them once the pool is closed and again 15 s later, and
  a commit later than that is the window left, each wipe's own (a second wipe within the 15 s never shortens the first
  one's late pass). **Another process holding the store (R792).** A second copy of the app or a database tool that has the
  store open keeps the unlinked files alive through its own descriptors and can go on committing into them, salt included
  (measured: 5 runs of 5 left it without kept descriptors, 1 of 5 with them). The erase never waits on such a process and
  never signals it. Once every key is destroyed (on the panic path, also once the app is offline and its own pool is closed),
  it takes SQLite's lock bytes on the kept main files and log indexes in one non-blocking attempt, so a holder between
  transactions is refused when it next begins one (taken only then: POSIX locks belong to the process, and closing any
  descriptor this process has on the file, the erase's own overwrite or the pool's close, would drop them); it asks each kept
  main file, log and log index with one `F_GETLK` (the shared locks SQLite holds for as long as a connection is open in WAL
  mode; never this process's own, and no process id is read); and while a holder is seen it rewrites through its kept
  descriptors every 100 ms for at most 2 s, each pass stopped at the bound and each file rewritten up to its size when kept
  plus 256 MiB, so a holder that grows the shared file cannot make the erase fill the disk; then (R796) one more rewrite,
  under a 2 s bound of its own, always runs, whatever was found; the panic wipe's 15 s late pass
  does the same before it lets its descriptors go (its finding is logged, without a path). The report says `other_holder`:
  `none` (none SEEN), `held` (one was seen at any point of the check, even if it let go before the end, since it may have
  written behind the last rewrite: the result says the erase may be incomplete, names
  closing that program or restarting the computer, and its `limit` no longer says that nothing can be read without the passphrase) or `unknown`
  (Windows, where an open file cannot be found from here, a platform whose lock record is not read, a check that failed, or a
  store file that could not be kept: said as such, never clean). Stated limits: a program that has the database open but holds
  no lock on it at that moment (in rollback-journal mode between transactions, under SQLite's `flock()` or no-lock VFS, or a
  process that opened the file without SQLite) cannot be seen, so the check can miss it and the result then says `none`
  (measured: such a process's next write was refused and left no salt, because SQLite rereads page 1 and finds it destroyed;
  a transaction already under way that commits page 1 after the last rewrite is the window left); a holder on another
  machine sharing the folder over a network file system may hold locks this machine cannot see; key files, the cache and
  `anchors.db` are not checked. With no other holder the check costs two probes per kept file and the one more rewrite (bounded the same way, heads first);
  a probe that could not tell is never cleared by a later one that saw nothing. Every file under the data
  dir the earlier steps did not
  handle is then overwritten in full, so a future large file there must get its own unlink-only step after its key is gone.
  A folder any walk of either erase could not list (R798, row 333: the keys folder, the copies beside each database, the app's
  own entries of a shared folder, steps 5b and 6, and the uninstall watcher's top-level, keys and data walks) holds files the
  erase never checked: the result is then "may be incomplete" (`unlisted_folders` in the panic report, a visible caveat ×12),
  the log says "could not check" with the count and each path as its role, and "destroyed" is said only when every folder was
  listed and every targeted file was overwritten. A folder that is not there is not one it could not list. A folder that can be
  listed but not searched (mode r--) counts too: an entry in it that cannot be looked at is never taken for a link, a file
  already handled or one that is not there; it is named as not overwritten and its folder as one it could not check, in both
  copies, and it never stops the erase. The log's path masking is told the erase's data folder, so it never makes again the
  folder the erase has just removed.
  From the moment an erase starts, and for the rest of the process, nothing in the app writes into the folder being erased or
  makes it again (R802, row 343): the erase latches it (`src/paths.py`, while the error journal's lock is held, so a record being
  written lets its file and lock file go first); `data_dir()` then refuses it on every thread, an interpreter audit hook refuses
  every Python open for writing, folder creation, rename, link, symlink and stdlib SQLite connect into it (a writer that kept a
  path from before the erase included; a call relative to a folder handle is placed through the handle's name and refused when
  it cannot be placed), and the store opener (a `file:` URI read the way SQLite reads it), the file lock and the atomic replace
  refuse it first. A store an override puts outside the folder (`DATABASE_URL`, `OO_COLUMNAR_DIR`) is latched by its own files.
  The panic wipe latches from its first step. Reading is never refused. The error journal never makes a missing data folder:
  with the folder gone, or latched, records go to stderr only, and a record never waits more than a few seconds on the journal's
  lock. `removed` is measured after the erase's last log line: a folder the erase removed that is there again reads "something
  recreated it, so the erase may be incomplete" (`folder_back`), and one it never removed reads "could not be removed"; both are
  visible caveats ×12. A secure uninstall latches the folder as soon as its watcher is started, and the watcher says the same two
  things after its wipe, and when the app had not stopped after the two-minute wait. After a wipe, requests that need the data
  folder are answered 503 ("restart the app") while health stays 200 and says `data-erased`, so the launcher neither loops nor
  starts a second server. R805: an erase outside the panic that keeps the folder closes this process's own pool on the store
  before it overwrites, and counts any connection it could not close (or could not count) as a holder ("may be incomplete",
  never "crypto-erased"); the free-space overwrite writes only on the drive that held the data (read at the latch; another
  drive, or one that could not be read, is "not overwritten" with the reason), into a private 0700 folder made without
  following links in the nearest folder above the erased one (inside it when it was kept), removed on failure and interruption
  too, keeps a 64 MiB disk reserve, and shows where it wrote; a scrub folder a crash left is removed at the next scrub only when
  it is a real folder of this user with the app's prefix. Not covered: a store or cache engine writing from C into a file it
  already held open, a write already past its open when the latch lands, a child process, and another process (R792 reports
  it); within this process, a kept folder (app-only scope) refuses every write of the app's under it until a restart.
  R806 (row 362): the erase makes nothing in the folder it erases (its targets are named, never made: no data folder, no
  `keys`), and in a folder of the app's own `keys` is the app's by its CONTENT, never its name: a real folder holding only the
  names the app writes there (`data_scope.APP_KEY_NAMES`, each with where it is written, and `.pending` with its private
  copies). A `keys` holding anything else, or that is a link, is foreign: only the app's key files in it are destroyed (a link
  is never followed), everything else is left byte for byte, every other entry of the data folder goes, and the folder is
  kept and said as "kept because it holds items the app did not create (count: N)" (a count, never the names), never "could
  not be removed" and never "destroyed"; one that cannot be listed is "could not check" (R798), never a count. Anything else
  still at the top of a kept folder (a removal that failed, or a file written there after) is said as "could not be removed",
  so "kept" never hides it. A `keys` that is a link is never followed, but the app's own signers write through one, so the
  result then says the app's keys may be where it points and were not destroyed, and is never clean. R807 (3): in shared scope
  (a folder the app does not own) the app's key files are matched by these EXACT names too, never by suffix, and a private copy
  only by its exact name plus the generated tail (`<key file>.<pid>.<thread>.<token>.new|rewrap`), so an operator's own
  `foo_ed25519.pem` stays byte for byte. The secure-uninstall watcher applies the same rules. The other folder names the app
  owns are still owned by name (row 378).
  R809 (row 381): a data folder on a drive the first-launch step marked (`OO_DATA_VOLUME_ID`) that is not there when the erase
  runs, or that holds another drive's marker, is never touched: nothing under it is read, erased, scoped or removed, the drive's
  id is kept (its data still exists), and the result is a FAILURE ("The data drive was not present. Nothing on it was checked or
  erased. The data on that drive still exists."), never "removed" and never clean, with no reassurance at all (the keys are on
  that drive, so nothing erased elsewhere makes it unreadable) and no free-space overwrite offered. What the overrides keep
  elsewhere (`DATABASE_URL`, `OO_COLUMNAR_DIR`) and the passphrase in memory are still erased, and counted apart ("Files erased
  outside the data drive"). A drive that is there has its device read before the erase and again after it: gone or changed is
  "partially erased, what was left could not be checked" (R797 / R798); the device is read on the RESOLVED folder, so a link to
  the drive is followed, and a store is "on the drive" by its spelling or its resolved path. The CLI says the same and exits 2
  (absent) or 1 (lost); with the drive absent or unidentified it runs before the app opens anything (`src/api/_panic_precheck.py`,
  row 388): asked first unless `--yes`, it erases what the overrides keep outside the drive without the database module (which
  cannot be imported without the drive), says "Files erased outside the data drive: N of M" (or that nothing was found there)
  and that the stores and keys on the drive were not erased, and still exits 2. A drive plugged in while the question waits is
  left whole (the operator agreed only to the rest), and another program holding a store outside the drive is said ("may be
  incomplete"); the CLI process opened no pool of its own, so its own connections count 0. The free-space overwrite after it writes
  nothing at the path of an absent drive (`scrub_not_done: "drive_absent"`) and never says that the corpus cannot be read.
  R812: a folder whose marker file is there and cannot be read is "The data drive could not be identified", the same failure
  (an empty mount point stays "not present"); the drive's identity (resolved folder's device and inode, a directory descriptor
  held on POSIX, and its marker id) is re-checked before the first write on it and before each later drive step, and on any
  change or unreadable identity nothing more on it is touched ("could not be identified" before the first write, "disconnected
  ... partially erased" after). Row 387: on POSIX the walks of 5b and step 6, the top-level listings and the removal go from
  the folder's handle held from the probe (every folder opened by name from it with `O_NOFOLLOW | O_DIRECTORY`, every file looked
  at, written and unlinked by name through its folder's handle; the folder itself is removed only while its path still leads to
  that very folder), so a drive or folder swapped mid-walk is never reached by its path; a folder on no marked drive gets the same
  handle. A folder below on another device (a drive mounted there mid-walk) is never entered or emptied and is named as not checked
  (the removal is the app's own walk by handle, never `shutil.rmtree`); a data folder moved away (or swapped for a link) mid-erase is emptied through its handle and never said to be removed; a refused database copy is kept by its name as the walk spells
  it, so a swap never gets it written (another name of it is still rewritten under that name); when no handle can be held the log says the walks go by path.
  THE WINDOW THAT REMAINS: on Windows (no folder handle here) the walks go by path, so a drive swapped between a re-check
  and the writes after it is reached by its path; on every platform the keys step still looks up its named files by path, and a folder of
  database copies is opened by its path (then used through that handle), each right after a re-check. An id the erase forgot is never
  restored, and a lost drive's result says the app no longer remembers it. When the drive is absent, unidentified, changed or
  lost, the database connections on it are NEVER closed in this process (`src/database/drive_pin.py`): SQLite deletes
  `<db>-wal` and `<db>-shm` BY PATH when the last connection closes, which with another drive at the path are that drive's
  files. They are pinned out of every close and never freed, so only the process exit releases them, and the result says the
  key to that drive's data stays in memory until the app is closed. The app then closes itself (row 389,
  `src/safety/panic.py:exit_after_panic`): the power button's graceful stop a few seconds after the answer is sent, and the
  process ends without it if it is still running 60 s later (status 1, so a forced end is visible). SQLITE_FCNTL_PERSIST_WAL is not reachable from our drivers.
  The same holds OUTSIDE an erase (row 390): when another drive is put at the data folder's path while the app runs (or the
  marked one is gone), every close of a pooled connection asks first whether the marked drive is still there
  (`data_volume.probe`), and a connection with a file in the data folder (its main file or one it ATTACHed) is pinned instead of
  closed: a pool recycle or overflow, the shutdown disposal and the `atexit` one. Every tracked connection on that drive, checked
  out or not, is also pinned when the watchdog finds the drive gone, at every engine disposal and at exit, since one a disposal
  leaves checked out is later freed with its pool, a close no patched close sees. A DuckDB serve on it is kept and its offload folder left, the write-back
  before the shutdown disposal does not open the file there (`drive-changed`), no offload folder is made or swept and the
  persisted rollup store is not opened there, no in-memory rollup or map is built from the library there, and a build or refresh refused for it says so (`drive-changed`, never an encryption
  or a missing passphrase). The question is asked again at each close, so a marker read
  that fails for a moment pins what was open in that moment (and a process out of descriptors reads the marker as missing, so it
  pins until the watchdog's countdown closes the app). LIMITS: a connection freed between the swap and the next of those moments
  (seconds) closes on the drive there; raw `sqlite3` connections a module opens and closes itself (the wiki dump index, the OSM
  reader, the keyword log scan) are not pooled and not covered: they open the file at the path, so they read or write the other
  drive's file, and close it whole.
  The lane databases' pools are closed only once their salt pages are gone, so closing them writes no log back first. A
  copy the app made of a database beside it (a repair's salvage and damaged copies, an encryption's pre-encrypt snapshot
  and in-progress copy, a retained pre-restore snapshot) is found by its name wherever that database is, the data dir or
  a folder `DATABASE_URL` points to: an encrypted one loses its head and is unlinked before the slow rewrite, a plaintext
  one is rewritten whole (a copy of a store not known to be encrypted always is, since a damaged copy's page 1 can stop reading
  as SQLite with plaintext behind it). The whole copy of the library that `open-omniscience migrate-countries` keeps in
  `backups/pre-country-form-<time>/` beside it goes too, by the panic erase and by the uninstall's wipe of the data folder (row 1623):
  a file goes only when its folder's name and its own are the ones that command gives, with the same time in both, so nothing else in
  a folder called `backups` is touched. A copy that is not removed is named with its folder: one behind a link (a link left in its own place too) or on another
  drive mounted there, one with a second name elsewhere (the uninstall, and a panic erase of a folder the app owns whole, remove that name
  and say it was not overwritten), and, by the uninstall, one beside a library kept outside the data folder;
  the uninstall's log, which never holds a full path outside the data folder, gives its name and its own folder's. A `backups`, or
  a folder of that name in it, that cannot be looked into (a link to a drive that is not connected, one that does not answer in time) is
  said and the erase goes on. LIMIT: a
  copy of a library that was renamed since is not known. One put elsewhere with `--backup-dir` is not looked for, and the command says so when it makes one. **A plaintext main database (R815, R817, row 392).** A main database
  known to be plaintext, in the data folder or where `DATABASE_URL` keeps it, has no key to destroy, so it leaves step 1's
  head-only passes. Its identity (device, inode, its folder's device, read with `lstat`) is read before anything of it is
  opened, and a file that is gone, cannot be identified, is a link or is another file is never touched; on the data drive the
  drive checks (R802/R805/R812) apply too. In pass 3's place each of its files (main, `-wal`, `-journal`, `-shm`) is opened
  no-follow through a handle on its folder, checked to be a regular file (a `-wal`, `-journal` or `-shm` with other names, on another device or unreadable is never written, and the result is never "in full"), its handle kept with the wipe's kept descriptors,
  what step 1 always destroyed at once destroyed through that handle (page 1 random, a `-wal`/`-journal` whole, the `-shm` head
  zeroed; R818), and unlinked at once. Row 617 (R905): before an encrypted verdict stands, the erase also samples the store's own body
  (every 4 KiB window after page 1 for a store of up to 96, else the first 32, the last 16 and 48 between; never SQLite's lock-byte
  page at 1 GiB). A window of zeros only (every byte zero; windows are 4 KiB-aligned, so a page of 512 to 4096 bytes lies whole in one, and a
  single data byte makes a window non-zero) is neutral and replaced by another draw. Every non-zero window examined must look like
  ciphertext (no run of 16 equal bytes, a byte histogram within chi-square 400 of uniform), and there must be at least N of them:
  for a store of up to 96 windows every window is examined and N is half of them, rounded up, and at least one; for a larger store N is 64, within a
  budget of 384 windows read (1.5 MiB). A failing non-zero window, too few non-zero windows within the budget, or any read error: the store is "not proven keyed": its body is overwritten in
  full and the state is not established. So a plaintext store whose page 1 an earlier, stopped erase (or an older build)
  destroyed is never taken for an encrypted one. Its stated limit: a plaintext store whose every examined non-zero window is
  already-compressed or encrypted payload would pass; the app's article bodies are zlib blobs, but its schema, titles, URLs and
  their indexes sit among the sampled pages and fail the test. Measured: real SQLCipher stores in WAL mode whose passive checkpoint a live
  reader held back (zero-filled pages inside them) stayed keyed in 10 of 10 trials at page sizes 4096, 16384 and 65536. Only at the very end of the erase, after every key, salt page and unlink, and only once
  the app's own pool on the store is disposed (R818 (b): disposal failed or unconfirmed leaves the body, said as "had its
  first page overwritten. The rest was not overwritten." with the reason), is every byte of each that holds data rewritten
  through the kept handle (`SEEK_DATA`/`SEEK_HOLE`, else the logical size stopping before the 64 MiB reserve, R797), after a
  `fstat` check that it is the same regular file, and fsynced; there is no deadline: the CLI prints, and the page shows before
  the request (only where the body is rewritten, not on Windows), that it may take several minutes, that closing the page
  does not stop it and quitting the app does, by when the file is already deleted, and a stop
  partway is said as "only partially overwritten" wherever a report is still made. The late pass, armed only after the body rewrite and the
  holder check (both use the kept handles), then rewrites page 1 again and closes the handles (R789); another holder is said under R792. Where
  an open file cannot be unlinked (Windows: no share-delete open here) the order is the old one, the first page then the
  unlink, said as "had its first page overwritten". A stated limit there: the fallback checks the pin and then writes by
  path, so a file swapped in at that name between the two can get its head written. It is never counted in "Wiped n/n": the result says it was overwritten in
  full, only partially overwritten or not overwritten, with the reason, whether it was deleted, and how many other names (hard
  links) for it remain; once it is overwritten in full or in part the result says those names now lead to the overwritten
  content, so a copy kept under another name is no longer usable; after a partial overwrite, that parts of the old
  content may still be readable through them. The sentence that nothing can be read without the passphrase (`_LIMIT_NOTE`) is said only when the main
  database is positively known to be encrypted, and says beside it what someone who also has the passphrase may still read (row 1579); a plaintext one fails closed to
  "not encrypted, old pages may remain on the disk, full-disk encryption is the remedy", one whose state could not be read to
  "could not be confirmed as encrypted", on the CLI, the HTTP answer, the page and the free-space overwrite after it.
  **Encrypted only on positive evidence (R819/R820, row 396).** A header that is not SQLite's is never by itself evidence
  of encryption (a plaintext store whose page 1 an earlier, failed erase randomised reads exactly so). The erase takes the
  encrypted path (three salt passes, no body rewrite) only when this process read the very file it pinned under a key, state
  the process already holds (`connect.opened_with_key`, by device and inode, never persisted; a plaintext open of the same
  identity forgets it); nothing of the store is opened or read for it before its key is destroyed. Every other main
  database takes the plaintext path above, and the verdict is settled after its first page and log were destroyed: its first
  16 bytes, read once through the kept handle before that, decide "not encrypted" when they are SQLite's own header whatever
  any record says; "encrypted" (no body rewrite, counted like the encrypted path) needs another header AND the app's
  record `at_rest_encryption.json` beside it naming this very (device, inode) as read back with the key AND a fast
  destruction that reached the first page and every log whole with no part refused; every other case (no record, an
  unreadable, malformed, oversized or linked record, a record from before R820 without an identity, another identity, a
  short read) is "could not be determined", with the full rewrite and R815 (3)'s note. The record is read no-follow through
  the pinned folder's handle, a regular file only, at most 64 KiB, and destroyed with its store (it is one of the app's own
  files, R806). It gets the identity only after a real keyed page read by the app's own engine (stat by path, never an
  open and close of the store's files, R789), atomically, and a plaintext open of the same identity removes it; a failed
  write never fails the open. Any replacement of the store (restore, repair, encrypt, decrypt) is a new identity, so a
  mismatch and the full rewrite. The result names one of three states on the CLI and in the HTTP answer
  (`corpus_encryption`): encrypted and its key destroyed (or its first page could not be overwritten, so its key may still
  be on the disk), not encrypted, or could not be determined; a store whose state could not be determined is never called
  "unencrypted" in words. The in-process evidence counts only while the process still holds a descriptor on that very file
  (POSIX: listed from the process's own descriptors, a `fstat` each, never a read), since only then can the file system not
  hand its inode to another file; a disposal of the app's pool forgets it all (restore, repair, unlock and power dispose
  before they swap files; an erase that disposes the pool itself asks for the evidence first, before it opens anything of the
  store, so only the pool's own descriptor can meet the test, then keeps a descriptor on that file until the end; on Windows
  it opens nothing, which would block the delete), and an open of the corpus known to be plaintext removes any identity the record names (an open whose kind
  this process cannot tell, after a disposal on another thread, leaves the record as it is). Where the file at the store's
  path is not the store, the record goes only from the pinned folder, through its handle: a link or another drive at that
  place holds another store's record, never removed. An encrypted main
  database whose first page could not be overwritten is said as such, and neither the result nor the free-space overwrite
  after it says that it cannot be read. The record's `.lock` goes with the record. LIMIT (Windows): the in-process evidence has no
  descriptor check there (an open file is not deleted or replaced while held, and the disposal forgets it; an NTFS file ID
  could be reused after a delete the app did not make while no pool was disposed, which is not guarded), and the
  first-page fallback never reaches "encrypted" from the record, so an erase there without in-process evidence says "could
  not be determined".
  **"Encrypted" is said only on evidence, everywhere (R821, row 400).** The same rule as the erase's, for every place that
  tells a person or a report that the corpus is encrypted: the Settings at-rest panel, the lock screen, `GET
  /api/system/doctor`, `GET /api/system/lock-state` (`at_rest_claim` and `at_rest_evidence` beside the lock word), the
  terminal panel, the benchmark and performance reports, the encrypt tool and `scripts/encrypt_db.py`, and the click-through
  harness. Evidence is a keyed open in this process, or this installation's record naming the very file: its (device,
  inode) AND an HMAC-SHA-256 of its first 16 bytes (its SQLCipher salt, read from the same descriptor as the identity, R789),
  keyed by a random 32-byte value kept in the same record (R828 (1)), so a file that later takes the same inode is never named
  by an older record; the erase checks the same MAC over the bytes it reads through its kept handle. The record never holds
  the salt or any byte of page 1: the MAC only lets a file that is present be matched, and a MAC of a random 16-byte value
  cannot give the value back. A record without the MAC (older builds, or one that kept the bytes) is no evidence. The record
  is destroyed in the erase's key-material pass on every path (CLI, HTTP, the locked app): read bounded and no-follow,
  overwritten in place, fsynced and unlinked right after the store's first page and before the key files and every bulk step;
  a failure is said as "key material may remain", never as destroyed, and the result is never clean (R828 (2)). It and its
  lock are never carried by a backup, export, field-data file or diagnostic bundle (R828 (3); every writer takes named files
  and none names it; a bundle's folder inventory may list its name and size, never its content). An entry goes when its file
  is replaced (the corpus swap of a restore, repair or rebuild, a lane switch) or opened as plaintext (decrypted, or another
  file at the name) (R828 (4)). Builds between R820 and R828 (on main only, never in a tag) wrote the 16 bytes into an
  entry as `head`: that field is dropped from every entry on each read and write, and the first open of a store after an
  update rewrites a record that still holds one. Every write of the record replaces its file, so its EARLIER versions sit in
  freed disk blocks that no rewrite or erase reaches: on an install that ran one of those builds, such a block may still hold
  a salt. Full-disk encryption is the remedy, as for every freed block. The erase never writes a record that has a second
  name (a hard link): that write would land in the other file, and the result says "key material may remain". LIMIT (security
  reads, row 400): the MAC's key sits in the record beside it, so the record proves nothing against someone who can WRITE the
  data folder; such a person can also replace the files themselves. A locked app holds no secret to sign it with. Its
  leftover write copies (`.tmp.*`) are destroyed with it. Outside the
  data folder, a record written by this process during an erase is not held off by the erase's latch. A header that is not SQLite's, alone,
  is "looks encrypted; not yet checked with your key"; SQLite's own header is "not encrypted", whatever the record says.
  The lock word ("unlocked-encrypted", "locked") stays a control word, never a claim: reports say
  "unlocked-looks-encrypted" without evidence. Nothing is encrypted, skipped as "already encrypted", recorded or finished on
  a header: the finish of pending stores and the encrypt route first prove the library with the held key (a read-only,
  cache-bypassing probe under the probe lock, recorded with the identity and first bytes taken before it only when they are
  unchanged after it), and `encrypt_db.py` without evidence changes nothing and says to unlock once and rerun.
  `--require-encrypted` needs the doctor's keyed reading after the walk, else it refuses as not verified. Every read of the
  record is no-follow, non-blocking, a regular file only and at most 64 KiB. LIMITS: the probe's before-and-after check does
  not see the library swapped away and back within the probe; on Windows the record read cannot refuse a link (no
  `O_NOFOLLOW`), though the size and regular-file checks hold.
  **A data folder the app does not own (R711).** Ownership is where the app put the
  folder, never what is in it (the app writes its own files at every start): the default location (unless it is a link to a
  folder elsewhere, or a mount point, one of the same disk included: row 1352) and the first-launch `OOS data` folder are the app's; a folder set by hand in `OO_DATA_DIR` is shared when it is, on the path it leads to, the
  home folder, a folder above it or one of its standard folders such as Documents, a drive root or a mount point, or when it
  holds any entry the app does not own (system clutter such as `.DS_Store` aside; the check stops at the first such entry).
  There every step above still runs by name, and the rest reaches only the app's own entries (`src/safety/data_scope.py`:
  its file and folder names, its databases' side files, its copy and staging patterns, an atomic write's temp and a lock
  beside one of them; kept complete by a test over the names the code joins onto `data_dir()`). **Ten folders are judged entry
  by entry, in either scope and by both erasers (row 378, R836/R837):** `models`, `cache`, `runtime`, `leases`, `wiki_dumps`,
  `osm_regions`, `osm_work`, `ip_geo`, `weather_context` and `osm_borders` (`data_scope.SHAPED_DIRS`). Only their first-level
  entries that fit a shape the app writes go (each shape cited where the app writes it); anything else, a link or an entry that is
  not a plain file or folder is left and counted, never followed and never named, and a folder still holding one stays, with the
  data folder, the result saying the erase of the data folder is not complete (what is left may be the app's own under an older
  name). `models/ollama` and `models/huggingface` are the app's only while their own first level holds nothing but Ollama's
  `blobs`, `manifests` and `manifests-v2`, or Hugging Face's `hub`, `xet`, `token` and `stored_tokens`, checked again through the handle that
  walks and removes them. Hugging Face's two token files are credentials and go in the early pass, right after the keys, overwritten
  and removed through their folder's handle (plaintext: never said "destroyed"): in a folder the app owns by their exact names in
  `models/huggingface` and `cache/huggingface` whatever else that folder holds, in a shared folder only in a home that fits the
  rule; one seen and left, or not overwritten and removed, is said ("a Hugging Face sign-in token may remain ... revoke it in your
  Hugging Face account", `hf_token_left`). An entry that cannot be looked at makes its folder "could not check", never named. In a
  shared folder an operator's empty folder at a shaped name is left, and a name that is a shaped folder's only through an ending
  the app strips (`wiki_dumps.tmp`) is not the app's. In a
  shared folder the bare cache names (`triton`, `inductor`, `nv`, `vllm`, `huggingface`) are left and counted; `vllm-config` goes.
  **A file with another name elsewhere on the disk (a hard link; row 438, R839 as amended by R840 and R841)** is judged by what
  it is, its link count read by `fstat` on the handle about to be written (a count that cannot be read counts as more than one):
  only one positively the app's own is overwritten whatever its other name (a key file only when every one of its names is in
  the keys folder or its `.pending`, counted through the held folder handle, since no copy of the public key is kept apart from
  the key file itself; an unverified one is never written, its name is removed and the result says its contents may still be
  readable through the other name; a store's main file at the app's own path, the columnar cache's key-derivation sidecar (the
  only columnar file holding the salt), a segment or a database copy a record names by identity, a plaintext store's log whose own
  valid header states the pinned store's page size), and the result says so; a store's name is the app's only where the app keeps
  its stores (the data folder itself, never a name deeper down), and a log or log index with another name is never tied to its
  store by its name alone (an encrypted store's log is said as a possible copy left; a late rewrite never reaches either); any other is never written, its name here is removed, it is counted once by identity and the result says its contents
  may remain under that other name; a possible copy of the corpus that is not positively the app's (a segment or copy no record
  names, a plaintext log not tied by its header) is left whole and said so. The at-rest record with another name stays refused.
  Any of these keeps the result from being clean (`linked_files`). The keys folder is opened once, no-follow, and walked by
  that handle (row 380); a link or special file in it is never written.
  **A whole-file rewrite is sparse-aware and disk-safe (row 332, R797)** in both erase paths: it writes only the regions of a
  file that hold data (`SEEK_DATA`/`SEEK_HOLE`), never a hole, so a sparse file (a virtual disk, a dump) never grows; where the
  file system cannot say, it writes the logical size; and before every chunk it checks the drive's free space and stops rather
  than leave less than 64 MiB free (every chunk, since a copy-on-write file system takes new blocks even for a rewrite in
  place). A rewrite that stops there, or on an error, is logged and reported as "partially overwritten" (bytes done of bytes
  known, never "destroyed"), the result is "may be incomplete", and the file is still deleted. The first page of every file
  (a salt page wherever the file is an encrypted database: a segment, a copy, the anchors database) is written before any reserve
  check, and the file is synced before its data regions are read; key files (in a shared folder too), sign-in token files and
  the logs that hold copies of a salt page (a store's, a copy's, a segment's, or one rewritten again in the late pass) are never
  held to the reserve, though they still skip holes; a segment body rewritten again in the late pass stays held to it. Where the
  drive's free space cannot be read through the file (Windows), the folder's is read. There is no time limit on a rewrite apart from
  the existing bound on the late rewrite of held files (R792). A file either erase could not overwrite at all (a read-only key
  file, a salt page whose write failed) makes the result "may be incomplete" too (`not_overwritten` in the panic report, a
  visible caveat ×12), counted once: a partial rewrite and a file it could not look at are said only under their own reason.
  Every other app folder is removed whole (`data_scope.WHOLE_DIRS`, which the shared-folder notice lists by name);
  `annotations`, `triage`, `bench`, `bulletin` and `diagnostics`
  always go, so an operator's own entry under one of those names there goes too; a
  `keys` folder loses the app's key files, every file named like one of its key forms (`*_ed25519.pem`, `*_ml_dsa_65.key`)
  and its `.pending` folder, and keeps the rest. Stated limit: the databases (the corpus, the custody log, the lane files
  `wiki.db`, `law.db`, `osm.db`) are erased by name in either scope, so an operator's own file under one of those names in
  that folder (which the app would have opened as its own) is erased too. The folder is kept, and the report says
  `scope: "app-only"` and names, without reading them, the entries left (`left_untouched`), the common names left
  (`left_common_names`), any of the app's own a removal failed on (`not_removed`) and, per shaped folder still there, how many
  entries in it were left (`shaped_left`, a count each). A scope that cannot be read counts as
  shared. A secure uninstall's watcher applies the same names and writes only a count of what it left to its audit log. That watcher (R792 part B) also keeps a descriptor on each SQLite file of an encrypted database through its
  unlink and, after its walk, does what the panic wipe does about another process holding the store (the lock bytes, one
  `F_GETLK` per kept file, a rewrite every 100 ms for about 2 s while a holder is seen, then always one more rewrite bounded
  by another 2 s plus the disk's flush, salt-bearing heads first, each file capped at its size when kept plus 256 MiB, at
  most 64 files kept); its audit log (`~/.open-omniscience-uninstall.log`) then says, without a path or a process id, that
  another program had the database open during the erase (once a holder is seen, never "none"), that it could not check
  (always so on Windows, and whenever a store file was a link, could not be kept or nothing was probed), or that none was
  seen. No line of that log names a path or a process id (row 334): a path is written as its role (`<data>`, `<home>/.../<file name>`, `.../<file name>`), and one it cannot read as `<path withheld>`. A holder with no lock at that moment, one using a locking scheme `F_GETLK` does not see, or one on another computer
  through a network share cannot be seen, so "none" is never a proof. Such
  a folder is also said at every start: a warning in the log and the terminal, and a notice on the unlock page and in the
  app, which carries a reason code and never the path. A step of the tidying after a completed erase that fails is
  named in the report (`after_erase_failures`), never answered as a failed wipe. **Honest limit:** overwrite-in-place does *not*
  guarantee unrecoverability on SSD/flash or copy-on-write filesystems — only full-disk
  encryption (LUKS/Qubes/Tails) plus key destruction does. Also exposed as a `panic` CLI and
  an `--ephemeral` mode (RAM-only data dir, wiped on process exit).
- **Protected fetch mode** (`src/safety/settings.py`, `fetcher.py`): routes the app's web
  fetches through a proxy you run (the newsletter mailbox pull, OpenTimestamps anchoring and the
  local-AI downloads connect directly, as the consent popup's transport lines above say, which is why the local-AI
  downloads are refused while protected mode is on, R763) and sends
  a generic User-Agent that does not name the tool, with ONE User-Agent exception (R657): an https request from a guarded session (the API clients built on
  `guarded_session`/`following_session`) to one of the Wikimedia hosts the app's Wikipedia, Wikidata
  and dump features call (any `*.wikipedia.org` edition, `www.wikidata.org`, `query.wikidata.org`,
  `wikimedia.org` for pageviews, `dumps.wikimedia.org`, `stream.wikimedia.org`, `ores.wikimedia.org`)
  keeps that client's descriptive User-Agent, because Wikimedia's API policy asks each tool to name
  itself. The list is `DESCRIPTIVE_AGENT_HOSTS` in `src/safety/fetcher.py`, and a test holds it equal to
  the hosts those clients are confined to; no other Wikimedia host is on it. The choice is made per
  request, so a redirect from a listed host to any other host gets the generic agent, and so does plain
  http and an address that either of the two URL parsers reads as a host off the list. The collector
  (`make_fetcher`) sends the generic agent everywhere, Wikimedia included. Those Wikimedia requests
  still go through the proxy, so they name the tool but not your address. Every in-app fetcher is built
  by `make_fetcher` (a test fails on any other module that builds one by hand; the release run's law
  probe did, and went out with no proxy in protected mode until R657). **Honest
  limit:** this cannot guarantee anonymity — you must run and trust the proxy (e.g. Tor)
  yourself. Refuses to enable without a proxy URL. HTTP/HTTPS proxies work out of the box;
  **SOCKS** proxies (e.g. `socks5h://127.0.0.1:9050` for Tor) use **PySocks**, which the app
  installs as a core dependency (R656; it was a separate `pip install pysocks` before).
  Names are looked up by the proxy, never by the app itself: `socks5://` is used as `socks5h://`
  and `socks4://` as `socks4a://`, and an HTTP proxy is handed the name (row 1327). A SOCKS4
  proxy that cannot look names up fails, and the app does not look them up in its place. The
  proxy's own address is the exception: give it as an IP address, or this computer looks up
  that one name. What does not use the proxy at all: the newsletter mailbox pull and
  OpenTimestamps anchoring, which connect directly and look their servers up here, as the
  Settings page and the network consent window say; and the local-AI installs, which refuse to
  start in protected mode.

These are local and loopback-only; the destructive/state-changing routes are protected by the
same cross-origin refusal middleware as the rest of the API.

## Reporting a vulnerability

**Please do not open a public issue for a security vulnerability.** Report it
privately by email to **open-omniscience@ideotion.com** with steps to reproduce;
we aim to acknowledge within a few days. A public GitHub issue is appropriate only
for non-sensitive, already-public security-hardening discussion.

Because the app is loopback/single-user, the main risk surface is the
ethical-fetch path and the evidence-verification guarantees above.

---

# Application-security audit (2026-06)

> ## ⚠ Disposition — this report is a RECORD of 2026-06-08, not a list of open findings
>
> **Every Medium and Low finding below has since been closed in code**, and the report
> was never updated, so it has been reading as a live to-do list for over a year. It is
> kept in full because its threat model, data-flow map and reasoning are still the best
> description of this app's attack surface — but the table below, not the sections after
> it, is the current state. Each verdict was re-derived from the tree on **2026-09-07**
> (`main`, the anchors are what proves it), never taken from a status line.
>
> | # | 2026-06 finding | State on 2026-09-07 | Anchor |
> |---|---|---|---|
> | S-001 | SSRF (CWE-918) | **Closed, including the residual.** Resolve-then-validate on the target, manual bounded redirects re-validated per hop on the page *and* robots paths. The `OO-D2-003` DNS-rebinding TOCTOU the report left open — the one thing "pin to the validated IP" was for — was live-reproduced and closed on 2026-09-07 by validating the address the connection *actually reaches*, not by pinning. In protected mode the proxy resolves the name, so the host's text is judged instead (the stated limit above). | `src/ingest/__init__.py::_guard_target`, `::_guarded_redirect_get`, `src/ingest/ssrf_guard.py`, `tests/test_ssrf_connect_guard.py` |
> | S-002 | Decompression-bomb / size DoS | **Closed.** `Content-Length` refused up front; the real (streamed) body is read in chunks against a running ceiling, so a gzip bomb is aborted mid-read rather than after materialising. | `src/ingest/__init__.py::_read_body` |
> | S-003 | CSRF on no-body POSTs | **Closed.** A middleware refuses any state-changing method whose `Origin`/`Referer` does not name this server, host and port (403), and since row 1078 (0.7) any that does not carry the per-start action token (403). A separate `Host`-header guard refuses a DNS-rebinding host with 421. | `src/api/main.py::csrf_and_security_headers` |
> | S-004 | CSV formula injection | **Closed.** Exported cells beginning `= + - @` or a control char are prefixed with `'`. | `src/utils/security.py::csv_safe_cell`, `tests/test_security_hardening.py` |
> | S-005 | `javascript:` URI in an `href` | **Closed.** A strict http(s) scheme allowlist runs on every ingested URL rendered as a link, server-side and in the reader. | `src/utils/security.py::safe_href` (call sites: `src/api/main.py`, `src/api/law.py`, `src/services/duckduckgo.py`) |
> | S-006 | No CSP / security headers | **Closed, including the residual (2026-09-28).** `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a `default-src 'self'` CSP with `frame-ancestors 'none'` ship on every non-Swagger response that reaches the header step (the Origin check's and the action-token check's own 403s do not, see the line above). The residual (NET-04) was `script-src 'unsafe-inline'`, held there by 656 inline `on*=` handlers and six inline `<script>` blocks. 0.5 row I (Q1127 = a) retired all of them: handlers became `data-on-*` bindings that `/static/oo-on.js` parses against an allowlist and never evaluates, and each inline block became a file. `script-src` is now `'self'` alone, so no nonce was needed. `style-src` keeps `'unsafe-inline'`, which was not ruled. | `src/api/main.py::_CSP`, `tests/test_inline_handler_ratchet.py`, `tests/test_security_hardening.py::test_script_src_allows_no_inline_script` |
> | S-007 | CORS `allow_credentials=True` | **Closed.** The app passes `allow_credentials=False`. (`src/config/settings.py` still declares a `cors_allow_credentials` default of `True`; nothing reads it — recorded here rather than changed, because removing a config field is a surface change, not a security fix.) | `src/api/main.py` CORS middleware |
> | S-008 | XXE (residual) | **Posture asserted.** Both untrusted-XML readers parse through `defusedxml`. | `src/wiki/dumpread.py`, `src/ingest/sitemap.py` |
> | S-011 | At-rest file permissions | **Closed at the level that bounds access.** The whole data dir is `chmod 0700` on creation, which is what stops another local user reading the corpus, keys and custody log; individual files keep their umask mode inside it. Best-effort and POSIX-only by design — full at-rest encryption remains the host's job (Qubes/LUKS), as the report itself says. | `src/paths.py::_ensure` |
> | S-009 | SQL/FTS injection — SAFE | **Still safe, and now guarded.** An injection-style search returns 400 or an empty match, never a 500. | `tests/test_security_hardening.py::test_injection_style_search_returns_400_not_500` |
> | S-010 | No eval/exec/pickle sinks | **Still true, and now guarded.** | `tests/test_repo_invariants.py::test_no_dangerous_eval_or_deserialization_sinks` |
> | S-012 | Indirect prompt injection — bounded | **Unchanged posture** (local model, no tools, output escaped and labelled as AI-derived). | — |
>
> The remediation roadmap in §5 is therefore **spent**: items 1–8 are done, including the
> `script-src 'unsafe-inline'` clause of item 5 (closed 2026-09-28).

The defensive security review of the ingest→store→process→present data path, its findings, and the hardening applied.

**In this part:**
- [Security report — Open Omniscience](#security-report--open-omniscience)


---

## Security report — Open Omniscience

**Target:** `/home/user/Open-Omniscience` @ `5780172` · **Date:** 2026-06-08 ·
**Mode:** defensive, read-only assessment (no code changed) · **Network:** OFF (no live
external target contacted; benign markers only) · **Proof trail:** [`HISTORY.md`](HISTORY.md) ·
**Machine-readable:** [`security_findings.json`](archive/security_findings.json) / [`security_findings.csv`](archive/security_findings.csv)

---

### 1. Executive summary & risk posture

Open Omniscience ingests **untrusted web content** (pages, RSS/Atom feeds, emails, market
pages, legal documents) into a local SQLite corpus, analyses it, and renders it in a
loopback-bound browser UI — a classic *hostile-input → store → process → present* pipeline.

**Overall posture: solid core, with defense-in-depth gaps at the edges.** The two highest-risk
classic sinks are correctly handled: **SQL/FTS injection is parameterized and proven safe**
(S-009, Verified PoC — SQL keywords become literal data and injection-style queries are
rejected with HTTP 400), and there are **no command/code-injection or insecure-deserialization
sinks** (S-010 — no shell/eval/exec/pickle/`yaml.load`). The GUI escapes ingested fields, the
ethical fetcher fails **closed** on robots uncertainty, signing keys are `0600`, and no secrets
live in code. **No Critical or High findings.**

The weaknesses that matter are **edge controls around hostile input**, all Medium:

1. **SSRF (S-001) — substantially closed; one residual.** The fetcher resolves and
   validates every target against private / loopback / link-local / `169.254.169.254`
   (cloud metadata), and follows redirects **manually with a per-hop re-validation on
   BOTH the page fetch and the robots.txt fetch** (the robots redirect chain was the
   last gap — it used `allow_redirects=True` and is closed by OO-D2-001).
   **Residual (OO-D2-003, Low/Rare):** a DNS-rebinding TOCTOU window between the
   guard's `getaddrinfo` check and `requests`' connect-time re-resolution. Closing it
   needs connect-time IP pinning (a custom `requests` adapter) and is tracked as
   hardening; it is mitigated by the public-IP-literal block and the curated catalog.
2. **Decompression-bomb / size DoS (S-002):** the 10 MiB cap is checked **after** the whole
   (auto-gunzipped) body is in memory.
3. **CSRF on no-body POST endpoints (S-003):** no token/Origin check; a visited web page can
   trigger scrapes (amplifying S-001), reseeds, or an actor-collapse on the local instance.
4. **CSV/spreadsheet formula injection (S-004, Verified PoC):** ingested titles/content are
   exported unneutralized.
5. **No CSP / security headers (S-006):** no backstop if any escape is missed, and the UI is
   frameable.

Plus Lows: a `javascript:`-URI link vector (S-005), permissive `allow_credentials` CORS (S-007),
at-rest file permissions (S-011), and bounded indirect prompt injection (S-012).

**Coverage statement.** I traced the ingest→store→process→present data path and every query,
render, and export sink, with safe local PoCs for the FTS and CSV paths. I did **not** perform
any **live external fetch** (network off) — so the SSRF redirect-bypass and the decompression
bomb are reasoned from the code + library behaviour and marked by their static confidence
(Inferred), not fired against a real host; I did not run a live cross-origin CSRF page against
the server (reachability is read from route signatures + the CORS config); and I did not read
all 236 modules (prioritised the data path and sinks).

---

### 2. Threat model & data-flow

**Assets:** the corpus + its provenance/integrity (a poisoned corpus → poisoned intelligence);
signing keys & the custody chain; the operator's host & privacy; the GUI session.

**Adversaries:** a malicious website/feed author serving hostile pages; a disinfo actor poisoning
the corpus; a web page the operator merely visits (CSRF); a crafted document/media file; a local
user on a shared host.

**Trust boundaries & STRIDE focus:**

```
 internet ──(B1)──> EthicalFetcher ──(B2)──> parsers ──(B3)──> SQLite corpus
   hostile           [S-001 SSRF,             feedparser/        [S-009 SQL: SAFE;
   pages/feeds        S-002 DoS]              trafilatura         S-004 CSV export]
                                              S-008 XXE(resid)]        │
                                                                       ▼
        browser <──(B5)── FastAPI render ◀──(B4)── analytics + local LLM
        [S-005 js: URI,    [S-006 no CSP,            [S-012 prompt-injection,
         S-003 CSRF]        S-007 CORS]               bounded — no tools]
```
- **B1 internet↔ingestion:** Tampering/DoS/SSRF — **S-001, S-002**.
- **B2/B3 parse↔store:** Injection — **S-009 (safe)**, **S-008 (residual)**; export **S-004**.
- **B4 process/model:** **S-012** (indirect prompt injection, bounded).
- **B5 present↔user:** XSS/CSRF/clickjacking — **S-005, S-006, S-003, S-007**.
- **at rest:** **S-011**.

---

### 3. Findings by severity

> Full schema (attack_vector, impact, evidence, fix, effort/risk) in `security_findings.json`.

#### Critical — none. · High — none.

#### Medium

- **S-001 · Ingestion · SSRF · CWE-918 · Inferred/Likely.** Fetcher checks only the scheme;
  `allow_redirects=True` with no re-validation; robots checked on the original URL only →
  redirect to loopback/RFC1918/`169.254.169.254`. *Fix:* resolve-then-validate (deny internal
  ranges + non-HTTP), manual bounded redirects re-validated per hop, pin to the validated IP.
- **S-002 · Ingestion · Decompression-bomb/DoS · CWE-400/776 · Inferred.** `max_bytes` checked
  after the full (gunzipped) body is materialised. *Fix:* `stream=True` + chunked read with a
  running ceiling; Content-Length precheck; bounded decompression.
- **S-003 · Presentation · CSRF · CWE-352 · Inferred/Likely.** No token/Origin check;
  no-body POSTs (`/api/sources/{id}/ingest`, scheduler, `/api/briefing/refresh`,
  `/api/law/track|seed`, `/api/integrity/collapse/apply_all`) are simple requests executable
  cross-origin. *Fix:* require a custom header (forces preflight) or validate Origin/Referer =
  loopback on all state-changing methods.
- **S-004 · Storage(export) · CSV formula injection · CWE-1236 · Verified (PoC).** Exported
  article cells not neutralized (`=OOAUDIT_MARKER()` survives). *Fix:* prefix cells starting with
  `= + - @`/control chars with `'` in both CSV exporters.
- **S-006 · Presentation · Missing CSP/headers · CWE-16/1021 · Verified (absent).** No CSP,
  `X-Frame-Options`, or `X-Content-Type-Options`. *Fix:* a header middleware with a strict
  `default-src 'self'` CSP (feasible — the UI is dependency-free), `nosniff`, `frame-ancestors
  'none'`, `Referrer-Policy: no-referrer`.

#### Low

- **S-005 · Presentation · `javascript:` URI in href · CWE-79/80 · Inferred/Likely.** Stored
  article URL rendered as `href` without a scheme allowlist (client + server `view_article`);
  `esc()` doesn't block the scheme. *Fix:* allowlist http/https before rendering; else inert text.
- **S-007 · Cross-cutting · CORS `allow_credentials=True` · CWE-942 · Verified.** Unnecessary
  (no cookies/auth); latent if origins widen. *Fix:* set `allow_credentials=False`.
- **S-011 · Storage · At-rest perms · CWE-311/732 · Inferred.** DB/cache/custody files use umask
  (often `0644`); only keys are `0600`. *Fix:* `0700` data dir, `0600` DB/custody/annotations;
  keep documenting host-level (Qubes/LUKS) encryption.
- **S-008 · Ingestion · XXE (residual) · CWE-611 · Hypothesis.** feedparser is entity-safe by
  default; no raw XML parser found. *Fix:* assert the posture; use `defusedxml` for any future XML.

#### Info (positive controls to preserve)

- **S-009 · SQL/FTS injection — SAFE (Verified PoC).** Parameterized `MATCH :q`; terms quoted;
  malformed → 400; ORM filters parameterized; no identifier/ORDER BY interpolation; no
  second-order query building found. *Keep* + add a 400-not-500 regression test.
- **S-010 · No injection/deser sinks; robots fail-closed; output encoding; keys 0600; no secrets.**
  *Keep as invariants* (extend `test_repo_invariants.py` to assert no `eval/exec/pickle/yaml.load`).
- **S-012 · Indirect prompt injection — bounded** (local model, no tools, output displayed escaped).
  *Keep the no-tools posture*; delimit data vs instructions; label model output as derived.

---

### 4. Data-flow / taint summary (source → sink verdict)

| Untrusted source | Sink | Neutralized? |
|---|---|---|
| GUI search/filter text | SQLite FTS5 `MATCH` / ORM filters | **Yes** — bound param + quoted terms (S-009, PoC) |
| GUI sort/identifier | — | n/a — no dynamic identifier/ORDER BY interpolation found |
| ingested URL / redirect target | `requests.get` (fetcher) | **No** — scheme-only check, redirects unvalidated (S-001) |
| ingested response body | memory (size cap) | **Partial** — cap applied post-download (S-002) |
| ingested feed XML | feedparser | **Yes (default)** — entity-safe library (S-008 residual) |
| ingested title/content | CSV export cell | **No** — formula injection (S-004, PoC) |
| ingested title/content/source | GUI `innerHTML` | **Yes** — `esc()` / `html.escape` on the rendered paths (S-010) |
| ingested URL | GUI/server `href` | **No** — scheme not allowlisted; `javascript:` survives (S-005) |
| ingested text | local LLM prompt | **Partial** — bounded (no tools); output displayed escaped (S-012) |
| cross-origin web page | state-changing POST | **Partial** — JSON endpoints preflight-gated; no-body POSTs are not (S-003) |
| stored data re-read | new query | **Yes** — no second-order query construction found |

---

### 5. Remediation roadmap (by exploitability × impact)

1. **S-004** (S/Low) — neutralize CSV export cells. *Verified, trivial, real operator impact.*
2. **S-003** (M/Low) — Origin/custom-header check on state-changing requests. *Closes CSRF; blunts S-001 amplification.*
3. **S-001** (M/Med) — resolve-then-validate + manual bounded redirects in the fetcher. *Closes SSRF; centralised in one path.*
4. **S-002** (M/Low) — streamed, bounded, decompression-capped fetch.
5. **S-006** (M/Med) — security-header middleware with a strict CSP. *Backstops any future XSS + clickjacking.*
6. **S-005** (S/Low) — http/https scheme allowlist on rendered links.
7. **S-007** (S/Low) — `allow_credentials=False`. · **S-011** (S/Low) — `0600`/`0700` file perms.
8. **S-009/S-010** (S/Low) — regression tests: search injection → 400 (not 500); no eval/exec/pickle in `src/`.

**Quick wins:** S-004, S-005, S-007 are each a few lines and low-risk; S-009/S-010 regression
tests turn the positive controls into guardrails.

---

### 6. Residual risk & assumptions

- **Host/isolation is load-bearing.** The design assumes a **single-user, loopback-only Qubes
  AppVM**. SSRF (S-001) and at-rest exposure (S-011) are substantially mitigated by that boundary;
  the risk rises sharply if the app is run on a multi-user host, a cloud VM with an IMDS, or
  bound beyond loopback.
- **No auth by design.** CSRF (S-003) is the price of a no-auth local API; the right control is an
  Origin/header check, not adding accounts.
- **Untested live behaviour.** SSRF redirect-bypass, the decompression bomb, and cross-origin CSRF
  were reasoned from code/library behaviour, not fired against a live host (network off). They are
  marked Inferred; a follow-up with a controlled local fixture server (operator-confirmed) would
  promote them to Verified.
- **Corpus integrity ≠ truth.** The product is intelligence; a determined actor can still *poison*
  the corpus (flood/echo) within the rules. The 0.06 source-integrity layer surfaces this; it is a
  mitigation of impact, not a barrier to ingestion (by deliberate design).

*Read-only assessment: no source was modified. Every claim traces to a line in
`HISTORY.md`. No weaponized payloads or secrets are included.*

