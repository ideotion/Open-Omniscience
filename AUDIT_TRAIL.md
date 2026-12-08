# AUDIT_TRAIL.md

Append-only ledger of audit runs against this repository. Newest first.
Each entry: date, commit, scope, headline findings, and a pointer to the full log.

---

## 2026-12-07 · Transversal audit edition 11 — follow-up fixes E1–E4 (fixes; entry added 2026-12-08)

- **Base commit:** branch cut from `main` at `2caf582c5` (the #2617 merge); merged as PR #2618
  (`562ef3476`, 2026-12-07). **Status: fixes for the edition 11 findings E1–E4; E5 left to the
  maintainer** (the 2026-12-08 backfill below is the decision on E5).
- **Scope:** the four doc findings of
  [`docs/audit/17_TRANSVERSAL_AUDIT_2026-12-05.md`](docs/audit/17_TRANSVERSAL_AUDIT_2026-12-05.md):
  `docs/ETHICS.md` + the eleven `docs/i18n/*/ETHICS.md`, `docs/QUICKSTART.md` + its eleven
  translations, `docs/HISTORY.md`'s TOC.
- **What changed (from the PR's shipped row):** the ETHICS licence paragraph says alpha, not
  pre-alpha, in en and all eleven locales (the audit had missed eight transliterated ones); the ETHICS
  banner's re-check date 2026-10-08 → 2026-10-26 (the v0.5.0 bump); QUICKSTART gives the v0.5.0 tag
  date 2026-11-02 (version set 2026-10-26) in en + eleven locales; the four HISTORY TOC anchors now
  use triple hyphens (12 of 12 resolve).
- **Record:** `docs/ledger/shipped.d/2026-12-07-docs-audit-edition-11-fixes-e1-e4.csv`.

## 2026-12-05 · Adversarial audit — edition 19: import, scraping and safety (report-only)

- **Base commit:** `main` at `940a9896` (read via the GitHub API; no local checkout — the audit
  environment had no repo egress, so nothing was live-tested: every quoted measurement is the
  repository's own, labeled as such). **Status: report-only; no fixes applied this session.**
- **Scope:** a critical, adversarial pass over the app's import, scraping and safety surfaces: the
  fetcher, robots and SSRF machinery, redirect whitelists, crawl and body bounds, mailbox TLS, the import
  queue and artifact defaults, the planted-check, the panic/secure-erase/uninstall surface, the
  cross-origin and Host-header guards, and the installer's supply chain.
- **Headline findings:** fourteen attacks walked statically, all defended as described (fail-closed
  robots with per-hop enforcement; connect-time DNS-rebinding guard; dual-parser redirect whitelists;
  10 MiB + wall-clock body bounds; clamped crawl budgets; pre-credential mailbox TLS; socket-level kill
  switch; merge-only restore with preflight refusals and opt-in-only unverified knobs; origin+port
  cross-origin refusal and Host-header rebinding guard; confirm-gated two-phase panic; 1,861-hash
  requirements lock). Two P3 residuals: the quarantine docstring says "REVERSIBLY" where the confirm
  text says "no reverse route" (an ambiguity against the project's own bar), and the installer's one
  un-hash-verified artifact is the app's own package (documented in the script, not verified in
  SECURITY.md). Two open questions (the Ollama download's integrity; the UI wording of
  `allow_unverified`).
- **Full log:** [`docs/audit/19_ADVERSARIAL_AUDIT_IMPORT_SCRAPING_SAFETY_2026-12-05.md`](docs/audit/19_ADVERSARIAL_AUDIT_IMPORT_SCRAPING_SAFETY_2026-12-05.md).

## 2026-12-05 · Performance review — edition 18: the app's hot paths at the 0.5.0/0.5.1 state (report-only)

- **Base commit:** `main` at `940a9896` (read via the GitHub API; no local checkout — the
  audit environment had no repo egress, so no live instance, browser or profiler ran this
  session; every wall-clock number quoted is the repository's own prior measurement,
  labeled as such). **Status: report-only; no fixes applied this session.**
- **Scope:** the app's hot paths re-read on current `main`: the frontend boot payload
  (the 46 script tags in `index.html`), idle polling (`/api/briefing`,
  `/api/scheduler/status`, the `/tasks` page), the paginated sources route, rate-limit
  responses, and the serving layer (gzip, cache headers, service worker); plus the
  disposition of the 2026-09-08 speed audit's open items against today's tree.
- **Headline findings:** that audit's biggest defects are verified fixed on `main`
  (gzip + ETag/no-cache on `/static/`; the bare `/api/sources` route now honors
  limit/offset with a measured 42.1% projection and no boot call; serve-stale background
  recompute for the polled counts; idle warmup; CSafeLoader). Still open: no code
  splitting, with the eager payload doubled to 3.61 MB of root-level JS (81% of it
  per-surface code parsed at boot for tabs the user may never open; +117% since the
  2026-09-08 audit measured 1,664 KB and an 8.1x long-task growth at 4x CPU throttle);
  the per-row groups N+1 on `/api/sources/` (verbatim, ~0.92 ms/row measured);
  `/api/briefing` still re-sends its full body every 15 s poll with no conditional path
  (79% of Home's idle bytes measured); the duplicate `/api/scheduler/status` poll; the
  unguarded `/tasks` health interval; and 429s without `Retry-After`. One unverified
  lead recorded (the 0.55-0.84 s llm/health-class probe, route not found under its
  2026-09-08 name; idle warmup may cover it).
- **Full log:** [`docs/audit/18_PERFORMANCE_REVIEW_2026-12-05.md`](docs/audit/18_PERFORMANCE_REVIEW_2026-12-05.md).

## 2026-12-05 · Transversal audit — edition 11 (docs coherence at the 0.5.0/0.5.1 state)

- **Base commit:** `main` at `940a9896` (read via the GitHub API; no local checkout —
  the audit environment had no repo egress, so `planned.py`, `lessons.py`,
  `i18n_report.py`, the ledger checks and `pytest` did not run this session; CI runs
  them per PR). **Status: report-only; no fixes applied this session.**
- **Scope:** transversal re-derivation of the cross-cutting docs claims (cycle&#8596;version
  mapping, stage/maturity claims, v0.5.0 date claims, locale claims, HISTORY anchors,
  the audit ledger itself, the ledger mechanics, the new `docs/i18n/` tree) plus the
  disposition of the 2026-10-08 docs-sweep (PR #1338, closed) against today's tree.
- **Headline findings:** the sweep's core fixes all survived the 0.5 flip intact; five
  P2 remain — ETHICS still says "pre-alpha" in its license-freedoms paragraph (and in
  the de/zh/hi translations), the ETHICS banner's "re-checked 2026-10-08" cites a
  version that did not exist until 2026-10-26, QUICKSTART gives v0.5.0 the 2026-10-26
  tag date (the tag sits on the 2026-11-02 merge `8cbb54ef4`), four HISTORY TOC anchors
  the 2026-10-08 sweep set to two hyphens need three (the headings use a literal
  " - "), and this trail itself stopped being appended after 2026-09-24 while ~60 audit
  artifacts landed since (the practice moved to shipped.d rows; the charter was never
  amended). Three P3 observations (the ledger fold was not run at the v0.5.0 release;
  a verbatim-English block in the French CONTRIBUTING; this session's measurement
  limits) and twelve verified-coherent areas.
- **Full log:** [`docs/audit/17_TRANSVERSAL_AUDIT_2026-12-05.md`](docs/audit/17_TRANSVERSAL_AUDIT_2026-12-05.md).

---

> **Backfilled on 2026-12-08** (the maintainer's decision on transversal audit edition 11,
> finding E5: the trail had not been appended since 2026-09-24 while audit runs continued).
> The entries from here down to the end-of-backfill line cover 2026-09-25 to 2026-11-23 and were
> written afterwards from the repo's own records [CODE-READ]: each run's file under `docs/audit/`
> (or `docs/product/`), the git history of the commit that added it and the PR merge that brought it
> to `main`, the `docs/ledger/shipped.d/` rows, `docs/ledger/RULINGS_INDEX.md`,
> `docs/process/DOCKET.md` and the release gates. Nothing was re-run. A field the records do not
> carry says "not recorded". Included: every dated run record under `docs/audit/` (walks,
> click-throughs, sweeps, reviews), the schema-freeze audit and the row I sweep report filed under `docs/product/`, and three
> audit runs that the gates, rulings and docket record but whose reports are not in the repo. Not
> entered: the 2026-10-28 test-hygiene sweeps named "audit" in their shipped rows (fault-reach,
> zero-iteration); they are test fixes with their own ledger rows, not audit reports.

## 2026-11-23 · "Audit 17" — report-only audit in PR #2318 (run date not recorded; dated by its first shipped fixes)

- **Base commit:** not recorded. **Status: report-only** (the docket calls PR #2318 "Audit 17,
  report-only"; it has no merge on `main`, so the report is not in the repo). Not the same document as
  `docs/audit/17_TRANSVERSAL_AUDIT_2026-12-05.md` (transversal edition 11); only the number is shared.
- **Scope:** not recorded beyond its finding ids: SEC-1, SEC-2, SEC-4, QUAL-1, PERF-1, PERF-3, PERF-4,
  FUNC-1, TRANS-3.
- **Disposition (docket rows 366, 372–376, 383):** findings in backup/encryption/restore went to one
  lane (row 366), the rest were hand-verified on `main` by another (row 372). Fixes: SEC-1 dependency
  advisories (row 373, PRs #2332 and #2336, 2026-11-23); QUAL-1 ruff ratchet, PERF-4 omni docstring and
  SEC-2 `sysctl` by full path (rows 374–375, PR #2338, 2026-11-23); SEC-4 innerHTML escape ratchet (row
  376, PR #2352, 2026-11-24); FUNC-1/PERF-1 re-index drain held during a committing import (row 383, PR
  #2411, 2026-11-25). PERF-3 and TRANS-3 got no row (scale measurements, not file:line defects).
- **Full log:** not in the repo (PR #2318).

## 2026-11-21 · Map marker hovers reach touch readers (row 268) — Chromium walk

- **Base commit:** not recorded. **Status: walk record with the fix in the same PR** (PR #2230).
- **Scope:** every marker `src/static/app-map.js` draws carries its hover in a `title` attribute, not an
  SVG `<title>` child, so the shared bubble opens on hover, focus and touch long-press; the walk covers
  the page and address markers, the others are covered by a node test only.
- **Full log:** [`docs/audit/map-marker-titles-r268-2026-11-21/README.md`](docs/audit/map-marker-titles-r268-2026-11-21/README.md).

## 2026-11-21 · Every map states its OpenStreetMap date; contested borders render contested (row 259) — Chromium walk

- **Base commit:** not recorded ("against the branch's own build"). **Status: audit with fixes in the
  same PR** (PR #2222).
- **Scope:** the 0.6 gate's two map exit items, over the one renderer `ooMap`.
- **Headline findings:** two of `ooMap`'s OSM sources drew undated (the OSM lane's object and cluster
  views; the downloaded-region preview, whose legend still said Natural Earth); both now state the
  extract's date or say it is not stated.
- **Full log:** [`docs/audit/map-vintage-r259-2026-11-21/README.md`](docs/audit/map-vintage-r259-2026-11-21/README.md).

## 2026-11-20 · Accessibility sweep at three widths (0.9 row D, S4, row 222) — report only

- **Base commit:** `main` at `91780c9eb`. **Status: report-only; no code changed** (PR #2192).
- **Scope:** axe-core 4.14.0 in sandbox Chromium on seeded state C, 1440/768/390 px, all themes for
  the colour rules; not the maintainer's click-through (Q1128).
- **Headline findings:** 259 runs, none failed; 11 finding rows from 8 distinct axe rules, nothing
  waived; each becomes its own fix row.
- **Full log:** [`docs/audit/a11y-sweep-2026-11-20/README.md`](docs/audit/a11y-sweep-2026-11-20/README.md).

## 2026-11-20 · Security review for 0.9 (gate row E, row 221) — report only

- **Base commit:** `main` at `91780c9eb`. **Status: report-only; changes no code** (PR #2191).
- **Scope:** Tor-exit-resolve (I3), `oo-netcut` and Stem (I4), the self-update check (Q1136), the
  per-release no-telemetry re-check, and the SSRF and airplane guards against every host added since 0.3.
- **Headline findings:** four proposed rows (P1 self-update tags only, P2 disclose the topic-discovery
  result sites, P3 the vLLM port probe stops at the loopback refusal, P4 refuse the AI install in
  protected mode); row E stays OPEN.
- **Full log:** [`docs/audit/SECURITY_REVIEW_0.9.md`](docs/audit/SECURITY_REVIEW_0.9.md).

## 2026-11-20 · Schema-freeze audit: the judgement (0.8 row B)

- **Base commit:** facts read at `d8d5d6a06` by `scripts/schema_audit.py`. **Status: judgement, ruled
  R755; no schema change comes with it** (PR #2183).
- **Scope:** which migration the freeze starts after and which pending column or table is declared
  additive (choices F1–F8).
- **Full log:** [`docs/product/SCHEMA_FREEZE_AUDIT.md`](docs/product/SCHEMA_FREEZE_AUDIT.md) (facts in
  `docs/product/SCHEMA_FREEZE_INVENTORY.md`).

## 2026-11-20 · 0.6 row A click-through — climate, elections (S06-04 §4, Q1128 = a)

- **Base commit:** not recorded ("a fresh `main` checkout"). **Status: walk record with four fixes in
  the same PR** (PR #2177).
- **Scope:** Chromium walk in en, ar, hi, es, airplane mode throughout (every request to 127.0.0.1).
- **Headline findings:** the elections loader dropped the keys the projected tier needs; every ONI fetch
  reported a parser refusal for the documented header line; two English strings in translated surfaces.
- **Full log:** [`docs/audit/row-a-climate-elections-clickthrough-2026-11-20/README.md`](docs/audit/row-a-climate-elections-clickthrough-2026-11-20/README.md).

## 2026-11-13 · Audit recheck, two lanes (one states it rechecked every never-verified 0.5.0 audit item)

- **Base commit:** `main` at `ca1ab824` for one lane's recheck (its shipped row); not recorded for the
  other. **Status: fixes** — PR #1949 (linear HTML strips, `oo.env` written whole, safe bulletin links)
  and PR #2003 (items P3, P5, P11, P13, P16: restore inflation bound, atomic folder manifest, custody
  verify names its signer, R681); both merged 2026-11-14.
- **Full log:** not in the repo (the shipped row names a lane table outside it);
  the two shipped rows dated 2026-11-13 in `docs/ledger/shipped.d/` carry the detail.

## 2026-10-26 · The 0.5.0 close-out audit (gate 0.5 item 18, R189)

- **Base commit:** `eea913e7a`. **Status: fixes routed, not one PR** — a clear defect fixed under R185
  as each lane's next PR with «audit 0.5.0» in the PR body (R212); a design change written as a proposal.
- **Scope:** a workflow of 20 agents for quality, performance and vulnerability.
- **Headline findings:** 38 findings, 14 confirmed (3 high, 4 medium, 7 low), 0 refuted, 24 unverified
  and triaged (the recheck's verdicts folded the same day, R266); items 30–34 and 36 entered the 0.5 gate
  as 0.5.1 items (R213, R215).
- **Full log:** not in the repo (the gate names a project folder, `audit-0.5.0/`); see
  `docs/product/RELEASE_0.5_GATE.md` §1d item 18.

## 2026-10-15 · Row B1: the country form as a fact about the store — generated evidence (R136)

- **Base commit:** not recorded. **Status: evidence for the migration PR** (PR #1402).
- **Full log:** [`docs/audit/country-migration-generated-2026-10-15/report.json`](docs/audit/country-migration-generated-2026-10-15/report.json)
  (no README; scope from the commit subject).

## 2026-10-15 · Row D with real OpenStreetMap bytes, in the sandbox (0.5 row D, S05-04)

- **Base commit:** not recorded. **Status: measurements with fixes in the same PR** (PR #1398); stands
  in for part of the operator's reference run, not for the run.
- **Headline findings:** small real extracts settled at 6.0× and 7.5× their bytes; the preflight now
  carries an extrapolated worst-case disk figure and a warning; the search-index build reads a page at a
  time; notable-first search.
- **Full log:** [`docs/audit/osm-real-extract-2026-10-15/README.md`](docs/audit/osm-real-extract-2026-10-15/README.md).

## 2026-10-15 · Analytics 4–5 look on rows the app's own walk code wrote (R133)

- **Base commit:** not recorded. **Status: walk record** (PR #1396); does not close row F's «render
  from real rows» clause (stand-in rows only).
- **Headline findings:** 80 runs, 2,325 checks, 0 FAIL, 0 requests off the loopback origin.
- **Full log:** [`docs/audit/analytics45-generated-look-2026-10-15/README.md`](docs/audit/analytics45-generated-look-2026-10-15/README.md).

## 2026-10-12 · The Chromium look at analytics 4 and 5 (row F)

- **Base commit:** `main` at `6c858f353` plus the CSS rules the walk found. **Status: walk record with
  a 390 px column fix** (PR #1340); does not close row F's «real rows» clause.
- **Headline findings:** 80 runs, 2,245 checks, 0 FAIL; the four mutation checks all caught.
- **Full log:** [`docs/audit/analytics45-look-2026-10-12/README.md`](docs/audit/analytics45-look-2026-10-12/README.md).

## 2026-10-06 · Row I closing sweep — CSP, every drop-down, three widths, every theme (gate row I, S05-09)

- **Base commit:** not recorded as one commit; the report names the commits each measurement ran at
  (the second sweep ran `scripts/csp_sweep.py` as of `ad551d20`). **Status: sweep with two fixes in
  the same PR** (PR #1324); closes the UX pass under R126.
- **Headline findings:** the second sweep is the record: 0 of 45 runs had a CSP violation (3 widths ×
  15 theme settings), 6,798 picks read back holding, 0 reverted; fixed the AI-backend select flipping
  back after a pick and `python -m src.api.main` importing the app twice; H3 measured.
- **Full log:** [`docs/product/ROW_I_SWEEP_2026-10-06.md`](docs/product/ROW_I_SWEEP_2026-10-06.md)
  (+ the run files in [`docs/audit/row-i-csp-sweep-2026-10-06/`](docs/audit/row-i-csp-sweep-2026-10-06/)).

## 2026-09-30 · Bulletin carrier — Chromium walk (row K)

- **Base commit:** not recorded. **Status: walk record for PR #1245.**
- **Headline findings:** the OpenStreetMap settings hint no longer says OSM data is kept out of
  bulletins; 0 page errors, 0 non-loopback requests.
- **Full log:** [`docs/audit/bulletin-carrier-2026-09-30/README.md`](docs/audit/bulletin-carrier-2026-09-30/README.md).

## 2026-09-30 · Onboarding tour and signed-evidence review — click-through (S05-11 S5, gate 0.5 row K)

- **Base commit:** not recorded. **Status: walk record, findings fixed before it was recorded** (PR #1240).
- **Full log:** [`docs/audit/onboarding-tour-2026-09-30/README.md`](docs/audit/onboarding-tour-2026-09-30/README.md).

## 2026-09-29 · Dossier seed — click-through (S05-11 S4, gate 0.5 row K)

- **Base commit:** not recorded. **Status: walk record, five findings fixed before it was recorded** (PR #1226).
- **Full log:** [`docs/audit/dossier-seed-2026-09-29/README.md`](docs/audit/dossier-seed-2026-09-29/README.md).

## 2026-09-29 · The Conjunction Lens across verticals — click-through (S05-11 S3, gate 0.5 row K)

- **Base commit:** not recorded. **Status: walk record, three findings fixed before it was recorded** (PR #1220).
- **Full log:** [`docs/audit/conjunction-lens-verticals-2026-09-29/README.md`](docs/audit/conjunction-lens-verticals-2026-09-29/README.md).

## 2026-09-29 · OSM's border convention as the default — Chromium record (0.5 row L, Q803)

- **Base commit:** not recorded. **Status: walk record for PR #1218**; 48 observations on a fixture,
  not OpenStreetMap data.
- **Full log:** [`docs/audit/osm-border-convention-2026-09-29/README.md`](docs/audit/osm-border-convention-2026-09-29/README.md).

## 2026-09-29 · The ranked table and the region choropleth — Chromium record (0.5 row E, S05-05 S3)

- **Base commit:** not recorded. **Status: walk record for PR #1215**; 30 observations on a fixture.
- **Full log:** [`docs/audit/osm-region-choropleth-2026-09-29/README.md`](docs/audit/osm-region-choropleth-2026-09-29/README.md).

## 2026-09-29 · OSM boundaries on the five maps — Chromium record (0.5 row E, S05-05 S2)

- **Base commit:** not recorded. **Status: walk record for PR #1213**; 30 observations on a fixture.
- **Full log:** [`docs/audit/osm-boundaries-clickthrough-2026-09-29/README.md`](docs/audit/osm-boundaries-clickthrough-2026-09-29/README.md).

## 2026-09-28 · Claim workspace steps ④ and ⑥ — click-through (S05-11 S2, gate 0.5 row K)

- **Base commit:** not recorded. **Status: walk record, six findings fixed before it was recorded** (PR #1210).
- **Full log:** [`docs/audit/claim-trail-export-2026-09-28/README.md`](docs/audit/claim-trail-export-2026-09-28/README.md).

## 2026-09-28 · Import dialog walk

- **Base commit:** not recorded. **Status: walk record with fixes** (PR #1205).
- **Headline findings:** a failed run's rows drawn under the next import; a failed import saying its
  later stages were done; a Stop mid-merge reading "Failed" with a database error.
- **Full log:** [`docs/audit/import-dialog-walk-2026-09-28/README.md`](docs/audit/import-dialog-walk-2026-09-28/README.md).

## 2026-09-28 · Claim workspace — click-through (S05-11 S1, gate 0.5 row K)

- **Base commit:** not recorded. **Status: walk record, two findings fixed before it was recorded** (PR #1205).
- **Full log:** [`docs/audit/claim-workspace-clickthrough-2026-09-28/README.md`](docs/audit/claim-workspace-clickthrough-2026-09-28/README.md).

## 2026-09-27 · The delegated 0.4 fix-check walk (rows H–U and R, R37)

- **Base commit:** a read-only worktree at `9eb10528` (PR #1191 after batch B30); the last 2 items
  checked on `38965c0e`. **Status: fix-check** (PR #1191).
- **Headline findings:** every row's click-through clause passes; 117 of the 119 re-walk items fixed on
  the walked build, the last 2 after.
- **Full log:** [`docs/audit/delegated-fixcheck-2026-09-27/README.md`](docs/audit/delegated-fixcheck-2026-09-27/README.md).

## 2026-09-27 · The delegated 0.4 re-walk (rows H–U and R, R36)

- **Base commit:** a read-only worktree at `0deff9c4` (PR #1191 after batch B19). **Status: walk of
  the fixed build** (PR #1191).
- **Headline findings:** of 234 first-walk defects checked, 227 fixed, 3 still present, 4 not checkable
  in a sandbox; 119 new items confirmed; no row closes yet.
- **Full log:** [`docs/audit/delegated-rewalk-2026-09-27/README.md`](docs/audit/delegated-rewalk-2026-09-27/README.md).

## 2026-09-26 · The delegated 0.4 click-through (rows H, I, J, L, M, N, O, P, S, T, U; R35)

- **Base commit:** `main` at `462145c`. **Status: walk record; the fixes followed in PR #1191** (the
  PR that brought this record to `main`).
- **Headline findings:** two rows pass, nine fail; 115 confirmed defects (5 P1, 38 P2, 72 P3).
- **Full log:** [`docs/audit/delegated-clickthrough-2026-09-26/README.md`](docs/audit/delegated-clickthrough-2026-09-26/README.md).

## 2026-09-25 · Living sources — click-through (S04-08 S6, gate row O)

- **Base commit:** not recorded. **Status: walk record, findings fixed before it was recorded** (PR #1185).
- **Full log:** [`docs/audit/living-sources-clickthrough-2026-09-25/README.md`](docs/audit/living-sources-clickthrough-2026-09-25/README.md).

## 2026-09-25 · Lane transport — click-through (S04-08 S5, gate row O)

- **Base commit:** not recorded. **Status: walk record, four findings fixed before it was recorded** (PR #1183).
- **Full log:** [`docs/audit/lane-transport-clickthrough-2026-09-25/README.md`](docs/audit/lane-transport-clickthrough-2026-09-25/README.md).

## 2026-09-25 · Storage budgets — click-through (S04-08 S4, gate row O)

- **Base commit:** not recorded. **Status: walk record, three findings fixed before it was recorded** (PR #1182).
- **Full log:** [`docs/audit/storage-budgets-clickthrough-2026-09-25/README.md`](docs/audit/storage-budgets-clickthrough-2026-09-25/README.md).

## 2026-09-25 · Scheduler lanes — click-through (S04-08 S3, gate row O)

- **Base commit:** not recorded. **Status: walk record, one finding fixed before the walk** (PR #1178).
- **Full log:** [`docs/audit/scheduler-lanes-clickthrough-2026-09-25/README.md`](docs/audit/scheduler-lanes-clickthrough-2026-09-25/README.md).

> **End of the 2026-12-08 backfill.** The entries below were written at the time of their runs.

---

## 2026-09-24 · Field diagnostics — first batch: six machines (analysis + plan)

- **Base commit:** `main` at `c8445c62` (PR #1170); written from the six all-diagnostics
  bundles, three release-run reports and three forensics notes the maintainer uploaded
  (raw bundles not committed — they carry local paths; every figure is quoted with its
  member). **Status: analysis; the fixes it plans went into the two PRs opened with it.**
- **Headline findings and disposition:** the analysis follows `docs/audit/15`'s provenance
  tags ([MEASURED] / [CODE-READ] / [ARITHMETIC] / [HYPOTHESIS]) — nothing quotes a
  speed-up that was not measured.
- **Full log:** [`docs/audit/16_FIELD_DIAGNOSTICS_SIX_MACHINES_2026-09-24.md`](docs/audit/16_FIELD_DIAGNOSTICS_SIX_MACHINES_2026-09-24.md)
  (+ the tables extract
  [`16_FIELD_DIAGNOSTICS_SIX_MACHINES_2026-09-24_TABLES.md`](docs/audit/16_FIELD_DIAGNOSTICS_SIX_MACHINES_2026-09-24_TABLES.md)).

## 2026-09-21 · Field-instance slowness at 1.3 M articles — analysis of the 2026-09-11 bundle and forensics

- **Base commit:** `main` at `68b295b` (2026-09-21). **Status: ANALYSIS ONLY — nothing
  in it was built at the time of writing.**
- **Headline findings:** maintainer report that fresh VMs on the latest repo were
  "very slow" and that indexing an imported 1.3 M-article database "would take months
  or years"; the analysis measures the bundle and forensics, verifies code reads against
  the tree, and marks every causal claim a [HYPOTHESIS] with the experiment that would
  settle it.
- **Full log:** [`docs/audit/15_FIELD_INSTANCE_SLOWNESS_2026-09-21.md`](docs/audit/15_FIELD_INSTANCE_SLOWNESS_2026-09-21.md).

## 2026-09-16 · Click-throughs — encrypted walk (Q1149 = a), import lifecycle (state D), Equal Earth maps (Q1128 = a)

- **Encrypted click-through (`13_ENCRYPTED_CLICKTHROUGH`):** the first UI walk recorded
  against a genuinely **encrypted** corpus (every earlier walk seeded with
  `OO_DB_PLAINTEXT=1`); the encrypted variant is now a named per-release ritual in
  `CLAUDE.md` and a bar on `RELEASE_0.4_GATE.md` row V.
- **Import-lifecycle click-through (`14_IMPORT_LIFECYCLE`):** state D only, a plaintext
  Chromium walk of a **real import** (a 24-article, 1.6 MB volume backup restored through
  the actual dialog on a fresh instance).
- **Maps click-through (`14_MAPS_EQUAL_EARTH`):** 36 observations — 5 surfaces + the
  worldview toggle × 2 widths × 3 locales (en/fr/ar), per `RELEASE_0.4_GATE.md` row R;
  records the false positive the run started as.
- **Full logs:** [`docs/audit/13_ENCRYPTED_CLICKTHROUGH_2026-09-16.md`](docs/audit/13_ENCRYPTED_CLICKTHROUGH_2026-09-16.md) ·
  [`docs/audit/14_IMPORT_LIFECYCLE_CLICKTHROUGH_2026-09-16.md`](docs/audit/14_IMPORT_LIFECYCLE_CLICKTHROUGH_2026-09-16.md) ·
  [`docs/audit/14_MAPS_EQUAL_EARTH_CLICKTHROUGH_2026-09-16.md`](docs/audit/14_MAPS_EQUAL_EARTH_CLICKTHROUGH_2026-09-16.md)
  (note: the two `14_` files are distinct audits of the same date, not a numbering error).

## 2026-09-08 · Transversal audit — edition 10 (full re-derivation, not a delta)

- **Base commit:** `main` tip at session start (`faff1fc4bc08b028a54ed76fc1b20c35a53d1f91`); commissioned
  as a general "transversal, functional, comprehensive audit" covering visual/UI, translation, code
  structure, function/tools/claims, documentation, and code health/simplicity/efficiency/safety —
  **report-only per the commissioning instruction; no fixes were applied this session.**
- **Method:** a 68-agent orchestrated workflow (20 generation agents, one per disjoint area of the ~46
  `src/` modules + docs/ledger/tests, + 48 independent adversarial skeptic re-verifications of every
  P0/P1/P2 candidate) plus a further set of facts the orchestrating session hand-verified directly
  (`mypy`, the correctly-pinned `ruff 0.16.6`, `bandit`, `pip-audit` against `requirements.lock`, a
  ledger conflict-marker/duplicate-key scan, the CLAUDE.md line ratchet). ~6.9M subagent tokens, 1,884
  tool calls, ~93 minutes wall-clock, zero agent failures. §2 of the full report first disposes of every
  P0/P1 from edition 09 (2026-07-25) against today's tree rather than re-deriving from scratch.
- **115 raw findings** — after adversarial re-severity-adjustment: **2 P0 · 13 P1 · 25 P2 · 26 P3 · 32
  positive · 16 info** (one raw P2 candidate was independently investigated and refuted). Two P0s: a
  live, reachable stored-XSS in the article-evidence-link `onclick` handler (the HTML-entity-escape
  defense doesn't stop an inner-JS-string breakout, decoded before the JS is compiled — a different,
  newly-live bug from the one the 0.0.9 audit's G1 closed); and a substring-containment bug in the
  bulletin narration's anti-hallucination grounding check (`"40"` reads as grounded against real
  `"1,240"`), which is the sole mechanical guarantee behind the shipped "every figure and name appears in
  the evidence" honesty claim.
- **Disposition of edition 09's P0/P1s:** the SOCKS/Tor airplane-mode bypass (09 §2, P0) is fixed and
  further hardened with an independent second connect-time SSRF guard — but the regression tests for the
  fix itself silently skip in every CI lane (PySocks isn't installed anywhere CI runs). The B6
  who/where/when gating bug, the folder-backup symlink-follow bug, the Pillow CVE, and the USER_MANUAL
  qualification-documentation gap are all genuinely fixed and independently re-confirmed. Two 09 items
  (a missing-rollback bug, a Tor-RESOLVE gate-doc mismatch) fell outside this session's 20 scopes and
  were neither re-confirmed nor found regressed.
- **Notable P1s beyond the P0s:** OpenTimestamps custody anchoring egresses to three public calendar
  servers with no consent-popup gate anywhere on three independent reachable paths (found from three
  different angles — the ingest pipeline, the API endpoint, and the manual UI button — a strong triple
  corroboration); the i18n completeness CI gate is structurally blind to the `t9()`/`t9m()` alias family
  used throughout newer UI modules, certifying green while ≥10 production strings (the top-bar Collection
  toggle among them) ship untranslated in all 11 non-English locales; six numbered UI invariants (#9-#13,
  #22) are still enforced by `test_ui_invariants()` but have silently vanished from CLAUDE.md's own
  numbered list — including a dangling self-reference proving it isn't a renumbering, i.e. rule (4)'s own
  failure mode has now happened to rule (4) itself; the source-qualification→collection promotion
  frontier is still fully unbuilt (re-verified fresh, not trusted from the 2026-09-06/07 inventory); a
  Mann-Whitney effect-size formula is mathematically wrong on an endpoint whose own docstring advertises
  "never a fabricated number"; and a watched-Wikipedia-page code path lacks the exact URL-validation guard
  its sibling dump-download path already has, with a live-reproduced host-hijack primitive.
- **What's holding up well:** locale key parity is exact (3,134/3,134) across all 12 languages with no
  lazy-MT leftovers found; the Observatory faithfully implements all five of its non-negotiable rules in
  actual code; the GUI gallery's scoping/consent/no-inline-handler discipline is genuinely clean; zero
  import/module drift across all 851 test files; the TODO/FIXME sweep of ~196k lines of `src/` is
  genuinely clean; `mypy`/the `ruff` style-lane ratchet/both i18n ratchets/the CLAUDE.md line ratchet all
  currently sit at exactly zero slack; and no composite/fabricated trust or quality score was found
  anywhere in the API surface examined.
- **Full log:** [`docs/audit/10_TRANSVERSAL_AUDIT_2026-09-08.md`](docs/audit/10_TRANSVERSAL_AUDIT_2026-09-08.md).

---

## 2026-08-20 · UI click-through — the browser-verification matrix expansion

- **Base commit:** `main` tip at session start; brief of record:
  [`docs/design/AUTONOMOUS_SESSION_BRIEF_2026-08-13_UI_CLICKTHROUGH.md`](docs/design/AUTONOMOUS_SESSION_BRIEF_2026-08-13_UI_CLICKTHROUGH.md)
  (this run executed the **stretch target** that brief's §8 worklist named, not a new commission).
- **Method:** the merged `scripts/ui_clickthrough_run.py` harness over
  `src/monitoring/ui_walk.py` + `ui_walk_playwright.py`, driven against live app instances in
  the three test states; the axes 08-13 left open were the point — the standalone Reader, a
  real-import state-D fixture, **all 17 themes**, five lens/sub-panel drills, and an a11y axis
  (axe-core 4.13.0, vendored and registered). 46 regression tests cover the runner.
- **23 findings** — 1 P1 · 7 P2 · 15 positive. Two the 08-13 worklist had named with a defined
  shape were fixed in the same session: the 375 px top-bar overflow (P1 from 08-13) and the
  post-import screen's untested content path.
- **What the widened axes bought, and would not have been found otherwise:** the AI pill's
  `ai-off` label sat at raw `var(--err)` **below AA text contrast on 13 of 17 themes** (worst
  2.41:1 on solar, against the pill's own 8 %-err tint) — invisible to every earlier 5-theme
  run; repaired with the recorded mix-toward-`--fg` pattern (55 %, worst 4.82:1), the state
  never having been colour-only. A second find on the app side: `#agenda-subonly` defaults
  checked and its bypass named only `imported`, so the corpus-**deduced** category — whose
  synthetic calendar can never be subscribed — was invisible in every agenda view at default
  settings, while the category filter still offered "deduced" as an empty lens.
- **Five instrument lookalikes recorded as method, not as defects:** a `.pill.warn`
  `querySelector` that measured the AI pill rather than the state label; a surface anchored on
  a by-construction-empty element; a breakpoint walk that *navigated* at 375 px (a different
  claim, and one invariant #2's own floor legitimately fails); a specimen selector derived from
  tag/class that returns the document's first match; and a sidecar API probe sharing 127.0.0.1
  with the harness's own browser, so the app's rate limiter can 429 it.
- **Verification stamp unchanged:** "Chromium-verified (remote sandbox) · awaiting human UX
  pass". Still open there: the 12-locale sweep (4 covered), the adversarial screenshot-reading
  rule, and the Gecko/AppVM bar.
- **Full log:** [`docs/audit/UI_CLICKTHROUGH_2026-08-20.md`](docs/audit/UI_CLICKTHROUGH_2026-08-20.md)
  + [`findings.csv`](docs/audit/ui-clickthrough-2026-08-20/findings.csv) (23) ·
  [`coverage.csv`](docs/audit/ui-clickthrough-2026-08-20/coverage.csv) ·
  [`evidence/`](docs/audit/ui-clickthrough-2026-08-20/evidence/) (15 committed of 69 produced).

---

## 2026-08-13 · UI click-through — 0.3 close gate row 8

- **Base commit:** `main` tip at session start; brief of record:
  [`docs/design/AUTONOMOUS_SESSION_BRIEF_2026-08-13_UI_CLICKTHROUGH.md`](docs/design/AUTONOMOUS_SESSION_BRIEF_2026-08-13_UI_CLICKTHROUGH.md).
- **Method:** row 8 asked for **either** a standing `ui_walk` runner **or** a defined human
  click-through. This session built the first: a real Playwright-backed `UiWalkDriver`
  (`src/monitoring/ui_walk_playwright.py`) against the `Surface`/Protocol scaffold that had
  been in the tree since the row was written, driven against three live instances covering the
  brief's three test states. The harness is merged source with 31 regression tests, not a
  one-off script.
- **10 findings** — 1 P0 · 2 P1 · 1 P2 · 6 positive.
- **Row 8 closed** against its own literal wording. The fuller matrix (17 themes, the a11y
  axis, the Reader, the lens drills, the automatable honesty-rule checks) was recorded
  honestly as a **stretch target, not a condition** — and executed on 2026-08-20 (entry above).
- **Full log:** [`docs/audit/UI_CLICKTHROUGH_2026-08-13.md`](docs/audit/UI_CLICKTHROUGH_2026-08-13.md)
  + [`findings.csv`](docs/audit/ui-clickthrough-2026-08-13/findings.csv) (10) ·
  [`coverage.csv`](docs/audit/ui-clickthrough-2026-08-13/coverage.csv) (87 rows).

---

## 2026-07-28 · GUI audit — translation coverage, graphical quality, visual data representation

- **Base commit:** `main` tip at session start; brief of record:
  [`docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-28_GUI_AUDIT.md`](docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-28_GUI_AUDIT.md).
- **Scope + method:** a **static, source-level** audit, deliberately composing with (never
  restating) the 2026-07-22 behavioural GUI test — whose own §9 had asked for exactly this
  sweep. No browser was run: contrast is **computed** from the theme variables rather than
  sampled from pixels, and static matching misses interpolated strings, so **every count below
  is a floor**. The three stdlib probes that produced them are committed
  (`docs/audit/gui-audit-2026-07-28/probes/`) so a fix session re-measures rather than trusting
  the report.
- **Mental-model correction the audit had to make first:** a string not wrapped in `t()` is not
  thereby untranslated — `i18n.js`'s MutationObserver translates any text node or
  `placeholder`/`title`/`aria-label` whose normalized value matches a locale key. **The gap is
  a missing KEY, not a missing wrapper.** Filing the 539 keyed-but-bare `toast()` sites as
  "never translated" would have been a fabricated finding; they are ~120 ms English flashes.
- **Translation:** 471 DOM-reachable literals already keyed · **319 (272 distinct) with no key
  at all = permanently English in all 11 non-English locales** · 6 native `confirm()`/`alert()`
  arguments the walker can never reach. Two structural findings: the i18n gate is **blind to
  the UI engine** (`scripts/i18n_report.py` opens `index.html` only, so `app.js` and the other
  five surfaces are invisible to `--min 100`), and the largest single family — 33 distinct
  `"<Verb> failed:"` strings — collapses to **one** `OOI18N.tf()` template.
- **A non-negotiable breach, and the reason it leads the fix list:** the reader's two-class
  provenance HEADINGS (`From the source` / `Deduced by this app — less reliable` /
  `AI-derived — unreliable`, +7 more) are unkeyed — the labels that *carry the reliability
  claim* render English-only in 11 locales, so informed-consent layering degrades exactly
  where it is load-bearing.
- **Graphical:** `--warn` fails WCAG AA on **6 of 17 themes** — every failure a LIGHT theme,
  the identical signature invariant #23's `--caveat` fix already had (8/17). The inline-handler
  debt measured **~1.9× the ledger's recorded figure** (the recorded 295 counted `index.html`
  only). `prefers-contrast` is unhandled despite a `contrast` theme existing.
- **Visual data:** **8 `ooviz.js` primitives are built and tested with zero call sites** —
  including `pathWithGaps`, which draws a break instead of bridging a gap (the honest
  rendering). **This one was later REFUTED (2026-08-02) and the refutation is the more useful
  finding:** the namespace is `ooViz`, not `ooviz`, so a case-sensitive grep for a name nobody
  had read out of the export site reported absence where six primitives were already wired
  (22 `ooViz.` call sites in `src/static/*.js` as of 2026-09-07). The audit's own honesty note —
  that every count in it is a floor — applies in this direction too. 35 of 941 top-level `app.js` functions emit a table and never a chart. And
  `ooDonut` contradicts the project's own committed chart-decision framework (pie/donut only
  at ≤5 slices) with no slice-count guard, fed an unbounded language set.
- **Full log:** the brief itself (findings + the ordered 8-slice fix plan) ·
  [`i18n_missing_keys.csv`](docs/audit/gui-audit-2026-07-28/i18n_missing_keys.csv) (the
  worklist) · [`probes/`](docs/audit/gui-audit-2026-07-28/probes/).

---

## 2026-07-25 · Transversal audit 09 — 0.3 delta edition (security + functional)

- **Base commit:** `origin/main` @ `2aa8dc3`, fetched fresh at session start.
- **Method:** a 23-agent orchestrated workflow — 10 generation agents across three phases, then
  **13 independent adversarial skeptic re-verifications**, each with no access to the original
  claimant's reasoning and instructed to default to refutation. 12 of 13 candidate defects
  survived. Scoped as the "edition 09" that 07 and 08 anticipated: disposition of 08's Action
  Plan C, a fresh pass on the 2026-07-22 GUI report, an independent audit of every surface
  shipped 07-21 → 07-25 (the LLM/vLLM stack, the throughput brief, the source-management
  program), and a genuine bug-bounty pass — the part of the commission 07/08 did not cover,
  since neither was written as a security audit.
- **Two P0s, both real, neither leaking in shipped code:** (1) the **airplane-mode socket
  backstop is blind to the real destination host through a SOCKS/Tor proxy** — live-reproduced
  against a stub SOCKS5 server and hand-verified against the installed PySocks source; the
  destination is negotiated at the application layer, invisible to the four functions the guard
  patches, so the guard's own "whatever the code path" claim was false for exactly the
  transport at-risk journalists are told to use. (2) the 3-day-old **B6 eval-gated
  who/where/when extraction was completely inert** — `gate_languages_from_report()` read
  `report["by_language"]` where the persisted artifact nests it one level deeper, so every
  language was permanently gated "never evaluated"; it failed SAFE, and every unit test mocked
  the bug-matching shape, which is why it shipped green.
- **Four P1s:** a live-reproduced symlink-follow path traversal in folder-backup **restore**
  (the sibling *verify* function has the guard — a recurrence of a defect class this subsystem
  already fixed once); Pillow 12.2.0 pinned in `requirements.lock` with CVEs reachable through
  `POST /api/verify/image-metadata` (downgraded on reachability analysis to 2 of 13, both
  DoS); a missing `session.rollback()` letting one dirty-session exception cascade into
  permanently marking unrelated URLs as failed; and `USER_MANUAL.md` with **zero** mentions of
  the qualification lifecycle, which the 0.3 gate's own row 1 requires.
- **Positives:** the airplane guarantee held under direct adversarial review for every
  non-proxied path (stdlib sockets, asyncio, TLS, mailbox protocols); all 5 P0s from the
  2026-07-22 GUI report were independently confirmed FIXED across 4 distinct commits; all 5
  spot-checked non-negotiables held; bandit/secrets/SQL-injection otherwise clean.
- **Disposition: all ten Action-Plan-D items shipped the same day** (fix-forward session; see
  the `docs/ledger/shipped.csv` row "security — transversal audit 09 fix-forward"), including
  the two P0s, the traversal guard, the Pillow bump + lockfile regeneration, the rollback fix,
  the USER_MANUAL §3.3/§3.9 additions, and a ratchet extension so sibling diagnostic routers
  can no longer be invisible to the all-diagnostics completeness test.
- **Full log:** [`docs/audit/09_TRANSVERSAL_AUDIT_0.3_DELTA.md`](docs/audit/09_TRANSVERSAL_AUDIT_0.3_DELTA.md)
  (its own §12 carries the ranked Action Plan D).

---

## 2026-07-22 · Systematic GUI test & critical review (100-agent Chromium pass)

- **Base commit:** `main` tip at session start; brief:
  [`docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-22_GUI_SYSTEMATIC_TEST.md`](docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-22_GUI_SYSTEMATIC_TEST.md).
- **Method:** a 100-agent orchestrated run (14 walk/lifecycle/cross-cutting/perf agents →
  86 raw findings → a fresh-load adversarial skeptic re-verification of every candidate → 72
  merged findings after cross-group dedup) driving a **real Chromium browser** against the
  app across all three test states, on a synthetic corpus seeded through the real
  `index_article` chokepoint. All 5 P0s + 4 sampled P1s were additionally HAND-re-verified by
  the orchestrating session (source citations + fresh live reproduction) — 9/9 confirmed,
  zero false positives.
- **Headline positive:** the airplane-mode zero-egress guarantee held perfectly across
  thousands of requests under adversarial concurrent load — no agent, of 100, ever reached a
  non-loopback host.
- **5 P0s found** (see the full report for detail): the reader's "Related in your corpus" +
  near-dup badge query a dead legacy table with zero live writers; the `#net-coach` onboarding
  coachmark pointer-blocks the airplane toggle it points at; a rejected first-launch
  passphrase hides the whole create-passphrase form; at 375px several top-bar controls are
  pushed off-screen with no scroll affordance; the Settings text-size slider has no accessible
  label. Plus 24 P1 / 38 P2 / 5 optional findings, and 3 independently-confirmed-already-fixed
  known-open items.
- **Verification stamp convention introduced:** passing surfaces carry "Chromium-verified
  (remote sandbox) · awaiting human UX pass" — explicitly NOT the queued Gecko-verified(VM)
  bar, and it does not replace a maintainer click-through.
- **Full log:** [`docs/audit/GUI_TEST_REPORT_2026-07-22.md`](docs/audit/GUI_TEST_REPORT_2026-07-22.md)
  + machine-readable companions
  [`findings.csv`](docs/audit/gui-test-2026-07-22/findings.csv) (72 merged) ·
  [`coverage.csv`](docs/audit/gui-test-2026-07-22/coverage.csv) (179 rows) ·
  [`killed_findings.csv`](docs/audit/gui-test-2026-07-22/killed_findings.csv) (7 refuted).
- **Follow-up:** the report's 5 P0s were the seed of PR #740/#744's remediation, itself
  addressed across several later sessions (see `docs/ledger/shipped.csv`).

---

## 2026-07-21 · Transversal audit, 0.3 edition (delta audit vs 07)

- **Base commit:** `main` tip at session start; scoped as a *delta* against
  [`07_TRANSVERSAL_AUDIT_V01.md`](docs/audit/07_TRANSVERSAL_AUDIT_V01.md) (2026-06-12), per
  **THE 0.3 CLOSE GATE, row 2** in `CLAUDE.md`, not a re-derivation from scratch.
- **Scope:** (a) disposition of 07's own Action Plan B, checked against
  `docs/ledger/shipped.csv`; (b) a transversal pass (method/truth/disclosure, tamperability,
  scale, missing data, neutrality, bias) over every surface that shipped since 07, incl. the
  new law vertical and the super-groups/GROUPS hierarchy layer.
- **Headline:** 07's two core truths still hold (the honesty discipline is the right spine;
  labels alone don't make outputs true or understood). The corpus moved from a synthetic
  6.4k-article sample (07's T1) to a live ~500k-article corpus, an order of magnitude past
  it. Two concrete deltas flagged: the DB-10 §1b page-size A/B bench found and fixed a real
  encrypted-reopen defect but is **still pending its large-corpus run** (carried into the 0.3
  close gate as open); 07's proposed 100k-article `perf_harness.py` extension was **not
  done** — the only evidence at 500k scale is qualitative (maintainer field reports), not a
  repeatable harness run.
- **Full log:** [`docs/audit/08_TRANSVERSAL_AUDIT_0.3.md`](docs/audit/08_TRANSVERSAL_AUDIT_0.3.md)

---

## 2026-07-15 · External audit — full transversal / bug-bounty / docs-vs-reality

- **Commit audited:** `da393591` (branch `main`, fetched fresh from `origin`).
- **Auditor:** an autonomous AI audit session (1 lead + 3 parallel specialist sub-agents:
  security, code-quality, docs-verification).
- **Scope, stated honestly:** full static analysis of `src/` (ruff default + the security
  ruleset, with manual tracing of every suppressed warning), manual review of the four
  highest-stakes subsystems (SQL construction, the ethical-fetcher egress chokepoint, the
  custody-log crypto, secrets/config handling), `pip-audit`, secret-pattern scanning, 18
  documentation claims extracted from README.md and checked against source, and a CI-gate
  reality check. Explicitly NOT performed: live DAST/pentest, load/fuzz testing, container/
  cloud scanning (no such infrastructure exists for this local-first app), and a second-pass
  peer review of the report itself.
- **Two HIGH findings, both since RESOLVED:**
  - **OO-01** — a SQL-injection primitive in the backup-restore path (`src/backup/merge.py`):
    a table name from an untrusted restore artifact was interpolated into a quoted identifier
    with a `nosec` comment whose trust claim was factually wrong for that call site. **Fixed**
    (an allowlist-validated `_ident()` + `_SAFE_TABLE_NAME`, referenced inline at the fix site
    — "audit OO-01").
  - **OO-02** — the panic-wipe / secure-uninstall path overwrote only the first 4 MiB of each
    file regardless of size, leaving most of a multi-GB corpus unerased — directly undermining
    the feature's own threat model. **Fixed** via a two-phase crypto-erase
    (`src/safety/crypto_erase.py`): the quick pass destroys the SQLCipher salt page, making the
    encrypted corpus permanently unrecoverable at ANY size, with an optional full free-space
    scrub as defence-in-depth; the byte-overwrite-vs-SSD/CoW limitation stays honestly
    disclosed rather than falsely promised away.
  - Also found: a Medium supply-chain defect (a pinned `numpy` version not resolvable on
    public PyPI) and several Informational/Low docs-vs-reality gaps (the mypy ratchet vs. an
    implied zero-error gate, PQC signing off-by-default, a stale git-remote-tracking note).
- **Full log:** [`docs/audit/EXTERNAL_AUDIT_2026-07-15.md`](docs/audit/EXTERNAL_AUDIT_2026-07-15.md)

---

## 2026-07-13 · Cumulative integrity audit (0.2 cycle, S1–S6 all merged)

- **Base commit:** `a25e5ca2` (tip of `origin/0.2`, S1–S6 all merged).
- **Scope:** verify that everything the project CLAIMS shipped is present + correct in the
  current tree, *cumulatively* — i.e. not silently reverted by a later merge (the #548
  hazard). Read-only. Claim set: the 324 `docs/ledger/shipped.csv` rows + the `docs/ROADMAP.md`
  ✅ rows + the merged-PR history they reference.
- **Method:** a breadth scan (scripted) of every row's `key_paths`/referenced test file
  against the tree, plus a deep-verify agent fan-out over 16 curated high-value/high-risk
  claims (each independently skeptic-refuted; only survivors kept). Environment: py3.13 venv
  without sqlcipher3, so the encrypted-store + httpfs lanes honestly SKIP rather than being
  claimed as run.
- **Headline: the tree has HIGH cumulative integrity — no #548-style silent revert found.**
  Of 324 claims, only 1 absent artifact surfaced, and it was a documented, deliberate
  retirement (a superseded single-file backup CREATE path) rather than a regression; the one
  BUG-classed finding was a swallowed-exception diagnosability hole in seed CI-red, not a
  correctness regression. 0 vacuous tests found; the core honesty guards
  (`assert_no_score_fields`, `install_airplane_socket_guard`, the single-writer `WriterGate`)
  all confirmed present and import-time-enforced.
- **Full log:** [`docs/audit/CUMULATIVE_INTEGRITY_AUDIT_2026-07-13.md`](docs/audit/CUMULATIVE_INTEGRITY_AUDIT_2026-07-13.md)

---

## 2026-06-18 · Comprehensive audit + remediation (0.09 / v0.0.9)

- **Base commit:** `b75100e` (tip of the protected default `0.09`, PR #394 merged).
- **Branch:** `claude/eloquent-mayer-ouec0d` (at the `0.09` tip) → one draft PR onto `0.09`.
- **Environment advantage:** a real **Python 3.13.12** + pip were available (unlike the
  3.11-only assumption), so a `.venv313` was built (latest deps: starlette 1.3.1, sqlalchemy
  2.0.51, pytest 9.1.0) and **every gate was executed, not inferred**.
- **Static/boot gates GREEN as-found:** app boots (60 routes), ruff F+B pass, i18n 100% ×12,
  single alembic head (`a2b3c4d5e6f7`), mypy 120 ≤ 127, bandit clean, compileall clean,
  `node --check` clean, `test_repo_invariants` 70 passed.
- **Headline finding — the full test suite was NOT green as-found: 3 failed, 1748 passed, 6
  skipped.** All three reproduce in isolation and are unrelated to this PR's docs; **fixed** here
  (suite green after: **1751 passed, 6 skipped, 0 failed**, and 3.3× faster):
  - **A18-TEST-01 (S1):** `test_convergences_endpoint` — the catalog auto-seed was moved into
    `run_deferred_startup` (2026-06-18, `main.py:120`), so it fires on every TestClient lifespan and
    its auto-increment ids collide with the test's pinned `Source(id=901/902)` (`UNIQUE constraint
    failed: sources.id`). Fix: `OO_AUTOSEED=0` in `tests/conftest.py` (matches `OO_NO_SCHEDULER=1`
    + the existing `test_law.py:205` precedent; direct-seed tests unaffected).
  - **A18-TEST-02 (S2):** `test_disable_unmanaged_languages_endpoint` — a thread-unsafe
    `:memory:` engine shared across the TestClient portal thread ("no such table: sources"). Fix:
    `StaticPool` + `check_same_thread=False` (the pattern `test_convergence.py` already uses).
  - **A18-TEST-03 (S2):** `tests/test_ollama_store_detection.py:32` did `write_text` without
    `encoding="utf-8"` — flagged by the repo's own portability meta-test. Fix: add the encoding.
- **A18-CI-01 (S2, was RED → maintainer-authorized → FIXED):** these landed undetected because **CI
  never completes on `0.09`** — the tip `b75100e7` run sat `queued` and the prior 8 push-runs were
  all `cancelled` (`concurrency: cancel-in-progress` + rapid merges, `.github/workflows/ci.yml:13`).
  Fix: `cancel-in-progress` is now conditional (`github.ref_name != repository.default_branch`) so
  the default/release branch's own push runs run to completion (gate restored) while PRs and feature
  branches still cancel superseded runs. YELLOW trade-off (more runner minutes on the default branch).
- **Two S3 documentation contradictions FIXED (GREEN):** the UI tab renamed *Temporal map → World
  map* (2026-06-18) was stale in `README.md`/`docs/USER_MANUAL.md`, whose nav lists also still
  carried the dissolved **Source integrity** + retired **Search**/**System** sidebar entries.
  Reconciled to ground truth (`src/static/index.html`); historical/planning docs left as records.
- **Verified FALSE POSITIVE (no change):** supergroup `article_count` uses `max()` — the documented
  "articles = max member" honest convention (`src/api/insights.py:854`), not a bug.
- **Known/tracked, unchanged:** CSP `unsafe-inline` (`OO-D12-001`), Ollama clearnet pull (by
  design), SSRF TOCTOU (`OO-D2-003`), `ALLOWED_ORIGINS` env (S3).
- **Full log:** [`docs/archive/audits/AUDIT_LOG_2026-06-18.md`](docs/archive/audits/AUDIT_LOG_2026-06-18.md)
- **Source files changed:** `tests/conftest.py`, `tests/test_managed_languages.py`,
  `tests/test_ollama_store_detection.py` (test-baseline), `README.md`, `docs/USER_MANUAL.md`
  (docs-coherence). The closed 29-finding `findings.csv` ledger was intentionally not touched.

---

## 2026-06-15 · Autonomous solo session — run-verified audit + docs-honesty fixes

- **Base commit:** `00923bb` (tip of `0.09`, PR #221 merged).
- **Branch:** `claude/solo-audit-2026-06-15` → PR onto `0.09` (docs-only).
- **Environment advantage:** Python 3.13.12 + all extras + node 22, so **every gate
  was executed**, not inferred. Baseline RE-ESTABLISHED green: **1306 passed / 4
  skipped**; mypy 114 ≤ 127; bandit clean; pip-audit clean; i18n 100% ×12; alembic
  applies + no drift; `compileall` clean; 0 `TODO/FIXME` in `src`. ruff 239 (advisory,
  `continue-on-error`). vulture/radon not installed → not run (noted, not asserted).
- **Headline findings (both honesty / D14, both *under*-stating reality — no
  overstatement violation, but misleading):**
  - **OO-D14-010 (S2):** the RC gate `RELEASE_0.1_RC_GATE.md` understates shipped
    progress — agenda views, corpus sub-tabs, indices-on-`ooChart`, `ooTimeScope`,
    reader-reads-stored-rows and convergence slice 1 are all shipped in code yet
    listed ⬜/🔶. Reconciled conservatively (only code-spot-checked rows advanced).
  - **OO-D14-011 (S3):** the README sidebar sentence is stale (lists a "System" group
    + a "Search" sidebar tab + a "Help/docs reader" sidebar entry that no longer match
    the shipped nav — System group removed 2026-06-15; search is the top-bar omnibar;
    Help is the top-bar `?`). Code is correct; the doc was fixed.
  - **No new S0/S1 code finding.** The single-fetcher / kill-switch / no-composite-score
    / robots-fail-closed / loopback-bind / zero-network-boot controls re-confirmed by
    the passing invariant suite.
- **Backlog triage:** `field-test-2026-06-15/LEDGER.md` items A–AC re-grounded; three
  well-diagnosed, low-risk maintainer-reported bugs shipped as their own PRs this
  session (V airplane-paused-status, R sidebar-expand, H stat-labels). Item Y (bar
  charts) DEFERRED on a real bar-baseline honesty question; Item N (Trust tabs) is a
  Class-C "help me decide" left untouched; Item X (TM doesn't open) not reproducible
  statically (likely stale build).
- **Full log:** [`docs/archive/audits/AUDIT_LOG_2026-06-15_solo.md`](docs/archive/audits/AUDIT_LOG_2026-06-15_solo.md)
- **Action plan / decisions / PR stack:**
  [`docs/archive/audits/ACTION_PLAN_2026-06-15_solo.md`](docs/archive/audits/ACTION_PLAN_2026-06-15_solo.md) ·
  [`docs/archive/SOLO_SESSION_DECISIONS.md`](docs/archive/SOLO_SESSION_DECISIONS.md) ·
  [`docs/archive/SOLO_SESSION_PR_PLAN.md`](docs/archive/SOLO_SESSION_PR_PLAN.md)

---

## 2026-06-15 · Audit remediation pass (acts on the 2026-06-14 findings)

- **Base commit:** `6b4ff13` (tip of `0.09`; the #158 claim sweep already landed).
- **Branch:** `claude/great-galileo-l2kfmn` → PR onto `0.09`.
- **Environment advantage:** unlike the read-only audit, this pass had Python 3.13
  + all extras + node 22, so every fix was **verified by running** the suite
  (baseline 1160 passed / 6 skipped green; mypy 114 ≤ 127; bandit clean; i18n 100%
  ×12). No headless browser — frontend changes are `node --check`'d + test-pinned,
  not visually verified.
- **Plan:** [`docs/archive/audits/ACTION_PLAN_2026-06-14.md`](docs/archive/audits/ACTION_PLAN_2026-06-14.md)
  (every finding → decision → status → resolving commit).
- **Resolved (verified):** OO-D2-001 (robots-redirect SSRF + tests), OO-D3-001/
  OO-D5-002/OO-D10-001 (dead-config prune + data-dir divergence), OO-D7-001
  (savepoint upsert), OO-D10-002 (credibility-column serialization guard test),
  OO-D9-001/OO-D14-001/-003/-004/-005/-006/-007/OO-D6-001 (docs honesty sweep),
  OO-D15-001/-004/-005/-006 (i18n CI gate, pin pip-audit, generic extra-probe,
  fake-clock cache), OO-D13-001/-002/OO-D12-002 (a11y focus + esc()), OO-D3-002
  (privacy claim qualified ×12) + audit-07 **B1** (VADER framing caveat, LLM verify
  label, USER_MANUAL disclosures), OO-D8-001 (harness measures the named paths),
  OO-D5-001 + OO-D2-003 (auditability + SSRF-residual disclosures).
- **Re-verify corrections:** OO-D14-002 already fixed at HEAD; OO-D13-002
  recipe-toggles already labelled (only `fam-pick` needed it); audit-07 B1 VADER
  already disclosed on corpus-sentiment (the *framing* surface was the gap).
- **Deferred (with reason, raised as questions):** OO-D12-001 + OO-D2-002 (the
  199-handler→CSP migration — large + browser-unverifiable here), OO-D15-002/-003
  (ruff-blocking burn-down; win/mac graduation), the actual 100k perf run.
- **Pointer:** this remediation is one comprehensive PR; the 2026-06-14 log below
  remains the read-only finding source of truth.

---

## 2026-06-14 · Comprehensive read-only audit & handoff (0.09 / v0.0.9)

- **Commit:** `ba61162fedd02bd1787c7c15bc957526da2909d7`
- **Branch:** `claude/vibrant-fermi-15pxby` (tip of the `0.09` line)
- **As of:** 2026-06-14, 15:36 Central European Time
- **Auditor:** Claude Code (read-only role) — static-first; the app could not be
  run dynamically (sandbox Python 3.11 vs the project's >=3.13; deps not installed),
  so all dynamic checks are marked Unverified and replaced with static verification,
  a `compileall` syntax sweep, CI-as-evidence, and the existing test corpus.
- **Scope:** all 16 audit dimensions (D1–D16) across the core (`src/api`, ingest/
  fetcher, database/migrations, backup, llm, custody, safety), the frontend
  (`src/static`), config/installer (`install.sh`, `scripts/bootstrap.sh`,
  `pyproject.toml`, `.env.example`), CI (`.github/workflows/ci.yml`), and docs; plus
  the five constitution invariants. Five parallel sub-audits + hand-verification of
  the security/privacy/ethics-critical paths.

- **Headline findings:**
  - **The application is FUNCTIONAL and mature at 0.09.** Every stale `0.04` lead
    (non-functional build; `pillar2…6` fragmentation; competing `requirements*.txt`;
    dual master-index docs; `OLLAMA_HOST=0.0.0.0` / `OLLAMA_ORIGINS=*` /
    `AUTO_DOWNLOAD_MODELS=true`; curl|bash stale `0.03` branch; muddled Python target)
    was checked and found **resolved**. The pillars were deliberately **quarantined**
    (honest `quarantine/README.md`) for "pretending to work."
  - **No S0 blockers and no outright constitution violations.** All five invariants
    conform (auditability conforms *with caveat* — the tamper-evident custody trail
    is opt-in by default).
  - **Top open items:** ETHICS.md still future-tense ("when the software becomes
    functional" / "when implemented") — OO-D14-001 (S1); the unqualified "stays on
    this machine" claim vs proxy/Tor modes — OO-D3-002 (S1, awaits ruling); robots.txt
    redirects not SSRF-re-validated — OO-D2-001 (S2); docs describe a removed
    `POST /api/database/restore` — OO-D14-003 (S2); no i18n gate in CI — OO-D15-001
    (S2); 199 inline handlers + `unsafe-inline` CSP — OO-D12-001/OO-D2-002 (S2);
    palette/task-manager dialogs miss aria-modal/focus — OO-D13-001 (S2).
  - **Verified-strong:** the single mandatory `EthicalFetcher` (robots fail-closed,
    SSRF guard, kill switch, honest UA, Tor isolation); the import-time no-composite-
    score enforcement; CSV formula-injection defense + SQL parameterization + linear
    migration chain + single-writer transaction safety; loopback CORS/CSRF/bind;
    fully-local Ollama (no auto-download); zero-network airplane-mode boot; the gated,
    off-by-default DuckDuckGo channel.
  - 30 findings filed (mostly S2/S3; two S1 honesty items; one S0 = none). 8 themed
    remediation work packages, sequenced and dependency-aware.

- **Full log:** [`docs/archive/audits/AUDIT_LOG_2026-06-14.md`](docs/archive/audits/AUDIT_LOG_2026-06-14.md)
- **Note:** This run modified no source file. Only this trail entry and the audit log
  were written (and committed as audit-artifacts-only to persist in the ephemeral
  environment). In-flight PRs #150 (guided wizard) and #151 (task-manager Schedule
  subtab) were noted and excluded from the roadmap.
