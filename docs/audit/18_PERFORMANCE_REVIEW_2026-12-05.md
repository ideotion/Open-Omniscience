# Performance review, edition 18: the app's hot paths at the 0.5.0/0.5.1 state (2026-12-05)

**Target:** `ideotion/Open-Omniscience`, `main` @ `940a9896` (same base as edition 11, PR #2595).
**Mode:** report-only. No code changed, no fixes applied. **Provenance tags** per audit 15:
[MEASURED] (a number measured this session), [CODE-READ] (read in current source), [ARITHMETIC]
(computed from sizes read this session), [HYPOTHESIS] (unverified lead).

## 0. Method and session limits

- No local checkout was possible this session (no repo egress from the audit environment):
  every read went through the GitHub API. [CODE-READ]
- No live instance, browser, or profiler ran. Every wall-clock number below is either
  (a) computed from file sizes read this session, or (b) quoted from the repository's own
  measured artifacts, primarily `docs/audit/ui-visual-2026-09-08/SPEED_MEMORY_AND_STATES.md`
  ("the 2026-09-08 speed audit"). Quoted measurements are labeled as such and were NOT
  re-taken; their disposition against today's source is [CODE-READ].
- The eager-payload figures cover the 39 root-level JS files loaded by `index.html`;
  the 7 sub-directory files in the same script tags (`guis/boot.js`, `simple/boot.js`,
  `guis/gallery.js`, the three `simple/vendor` Preact UMD bundles, `simple/simple.js`)
  were not size-summed, so the payload is understated, never overstated. [ARITHMETIC]

## 1. Positives (verified in current source)

1. **Transport is optimized.** `GZipMiddleware(minimum_size=500)` is registered app-wide
   (main.py records the measurement: app-core.js -67.5%, index.html -72.8% under gzip),
   `/static/` carries a strong ETag with `Cache-Control: no-cache` (fast 304 revalidation),
   and `sw.js` is a same-origin, network-first shell cache that never touches API responses.
   [CODE-READ; percentages are the repo's own recorded measurements]
2. **The 2026-09-08 boot defect is fixed.** The bare `GET /api/sources` now honors
   `limit`/`offset`, supports a `fields=` projection (measured in main.py: id,name,rss_url
   = 301,256 bytes = 42.1% of the full 714,399), reads 8 of Source's 24 columns
   ("2.3-2.6x faster", audit A-025 item 30), and the frontend's `loadSources` no longer
   runs at boot at all. [CODE-READ]
3. **The polled count endpoints no longer recompute on the request thread.**
   `served_cache.py` implements serve-stale + one background recompute, single-flight
   cold start, keyed on the write gate's grants counter; its header records the 43 s
   `keyword_mentions` COUNT(*) it ends, and the 0% hit rate of the probe pair it replaced. [CODE-READ]
4. **First-call costs are pre-paid at idle.** `idle_warmup.py` opens the pool's base
   connections (each encrypted open pays a 1.2 s key derivation), parses the ring, event
   and stopword files, and memoizes the corpus total (4.4 s), on a bounded, interruptible
   idle thread that yields to any request. [CODE-READ]
5. **YAML parses with libyaml when the wheel carries it.** `safe_yaml.py` pins
   `CSafeLoader` over the pure-Python loader (recorded measurement: 411 ms vs 5 s on the
   1.4 MB `configs/sources.yml`); the 5 s/59 s first-read cost that produced
   `legacy_custody_on_ingest()` is documented and fixed. [CODE-READ]
6. **Search runs on FTS5** (`src/database/fts.py`); the keyword LIKE-prefix fallback
   documents a measured flat 45 ms at 400,000 keywords. [CODE-READ]
7. **Warm revisits are structurally free.** The per-surface `TAB_LOADERS`/`_loaded`
   architecture (measured by the 2026-09-08 audit: zero API calls and zero DOM growth on
   warm revisits for 14 of 15 non-Home surfaces) is unchanged in current source. [CODE-READ]
8. **The /tasks main loop now throttles when hidden** (`document.hidden ? 15000 : ...`),
   an improvement over the unguarded interval recorded on 2026-09-08. Partial; see F5. [CODE-READ]

## 2. Findings

### F1 (P2, frontend): no code splitting; the eager payload has doubled since 2026-09-08

- `index.html` loads 46 `<script>` tags, all synchronous: zero `defer`, zero `async`,
  zero `type="module"` (verified by regex over the served document this session). [CODE-READ]
- The 39 root-level files among them total **3,782,557 bytes (3.61 MB)**, against the
  1,664 KB decoded payload the 2026-09-08 audit measured: **+117% in under three months**. [ARITHMETIC]
- The Home + global chrome subset (app-core, app-shell, app-home, app-boot, i18n, oo-on,
  ooviz, data-volume, net-hosts, ai-pill, sw-register) is **714,680 bytes = 18.6%**; the
  per-surface remainder is **3,067,877 bytes = 81.1%**, parsed at boot for tabs the user
  may never open. Largest per-surface modules: app-map.js 401,582; app-backup.js 386,868;
  app-analysis.js 330,753; app-diagnostics.js 223,565; app-markets.js 196,149. [ARITHMETIC]
- The 2026-09-08 audit measured the felt cost of half this payload at 4x CPU throttle
  (its proxy for the several-year-old laptops this app names as its audience): DOMContentLoaded
  x2.46, long-task time x8.1, and 18.4% of the payload needed by Home, matching today's
  18.6% split. [MEASURED by the 2026-09-08 audit, quoted]
- **Suggested fix (not applied):** load per-surface modules on first tab activation through
  the existing `TAB_LOADERS`/`_loaded` pattern, e.g. by inserting the tab's script tag on
  first open. Offline safety is preserved because `sw.js` precaches the entire SHELL list
  (all 46 assets are in it today) and stays network-first; no bundler or routing change is
  required. This item scales with every future tab.

### F2 (P2, backend): per-row groups N+1 on the paginated sources route

- `src/api/source_management.py` still builds each row's `"groups"` as
  `[g.name for g in s.groups.all()]`, one round trip per returned row (`Source.groups`
  is `lazy="dynamic"`); no `selectinload`/`joinedload` anywhere in the module. [CODE-READ]
- The 2026-09-08 audit measured the marginal cost at about 0.92 ms/row (limit=100:
  85.5 ms vs limit=1000: 909.3 ms). The same file already batches `article_count` with a
  single `COUNT(*)...GROUP BY` and a maintained counter; the identical pattern applies to
  groups. It is a load-time cost (sources tab, batch-ingest picker), not an idle one. [MEASURED
  by the 2026-09-08 audit, quoted; fix pattern CODE-READ]

### F3 (P2, backend/idle bytes): /api/briefing has no conditional path

- `briefing.py` serves a cached structure, but no ETag, `If-None-Match`, or 304 path
  exists anywhere in the module. [CODE-READ]
- The 2026-09-08 audit measured this endpoint at 56,096 bytes per call, byte-identical
  across polls, **79% of Home's idle bytes**, fetched every 15 s; gzip now cuts each
  re-send on the wire, but unchanged content still re-transmits in full. A conditional GET
  keyed on the already-proven in-repo probes (`PRAGMA data_version` on
  `/api/insights/status`, the write-gate grants counter in `served_cache.py`) would
  collapse the no-change case to headers. [MEASURED by the 2026-09-08 audit, quoted; pattern CODE-READ]

### F4 (P3, frontend): /api/scheduler/status is fetched by two uncoordinated pollers

- `app-core.js`'s ambient `_pollActivity()` and `app-home.js`'s own live tick both call
  it; flagged by the 2026-09-08 audit and still present in current source. [CODE-READ]

### F5 (P3, frontend): the /tasks page's health interval ignores document.hidden

- `taskmanager.js`: the main loop now uses `document.hidden ? 15000 : (live ? 2500 : 6000)`,
  but the separate `setInterval(function () { loadHealth(); loadLlm(); loadEgress(); }, 15000)`
  carries no hidden check. The 2026-09-08 audit measured this page at ~1,620 req/hr while
  parked hidden, against a design comment that says it is meant to stay parked. [CODE-READ +
  MEASURED by the 2026-09-08 audit, quoted]

### F6 (P3, backend): 429 responses carry no Retry-After header

- `src/api/ratelimit.py` contains no `Retry-After`. The 2026-09-08 audit reproduced a
  429 without one after ~105 rapid calls against the sources route's own 100/hour limit;
  a rate-limited fetch currently renders as a legitimate empty state with no signal. One-line
  fix in the limiter callback. [CODE-READ + MEASURED by the 2026-09-08 audit, quoted]

### F7 (P3, frontend/micro): index.html ships ~79 KB of HTML comments

- 78,881 bytes of `<!-- ... -->` comments, 19.9% of the 396,652-byte document read this
  session. Gzipped on the wire; only worth stripping if a release-build step ever exists. [ARITHMETIC]

## 3. Open question (unverified lead)

- **Q1:** the 2026-09-08 audit measured `/api/llm/health` at 0.55-0.84 s and
  `/api/wiki/status` at 0.38-0.46 s per call, suggesting a live per-call probe. No route
  under either exact name was found in the current tree (searched llm.py and wiki.py); the
  routes may have been renamed, and `idle_warmup.py` now pre-opens pool connections (its
  header records the 1.2 s per-connection key derivation), which may cover part of the
  cost. Needs a live measurement; not verifiable statically this session. [HYPOTHESIS]

## 4. Suggested follow-ups (not applied)

1. F1: lazy per-surface script loading (largest lever; scales with every future tab).
2. F2: batch the groups read (the pattern already exists in the same file).
3. F3: conditional GET on /api/briefing (the probe patterns already exist in-repo).
4. F4 + F5: coalesce the duplicate scheduler poll; guard the tasks health interval.
5. F6: add Retry-After to 429s.

All are small, separable PRs; none change a data or behavior contract beyond what is stated.

## 5. Session measurement limits

- No local checkout (sandbox egress blocked); reads via the GitHub API only; no live
  server, browser, or profiler. Every millisecond number in this report belongs to the
  repository's own prior measurements and is labeled as such.
- Sub-directory static sizes (`guis/`, `simple/`) were not summed; the 3.61 MB figure is
  root-level files only and understates the true eager payload.
- This report is stacked on the edition-11 branch so both AUDIT_TRAIL entries merge without
  conflict; retarget to main after PR #2595 merges.
