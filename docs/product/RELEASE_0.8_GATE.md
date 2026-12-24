# Release gate — v0.8.0 · Conflict + the 360° dossier, and lane completion

> **PROVISIONAL ON THE V1 ROUND (`RC11` = b, 2026-09-29).** The maintainer re-opened all nine V1 rulings of
> 2026-09-07 (V1-1..V1-9): every row of this gate that cites a V1 ruling is provisional until the detailed V1 round
> is written and answered. V1-4 is already answered: PubMed BULK over the API («pubmed bulk prefered over API»).

**Status: OPEN — written 2026-09-15 from the answered roadmap sheet.** The checkable inventory for closing the
`0.8` cycle, the last alpha before the beta (Q101 = a: alphas are 0.4–0.8; Q112 = a, Q1204 = a; the sheet is
[`docs/design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md`](../design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md),
indexed in [`docs/ledger/RULINGS_INDEX.md`](../ledger/RULINGS_INDEX.md)).

**What is ruled here and what is not.** The theme is the approved V1 train's (`V1_PATHWAY_2026-07-14.md` §3,
ruled 2026-09-07: conflict / defense §4.4 with OpenSanctions removed by V1-3; the topic-dossier surface joining
news × laws × wiki × stats × patents × papers × events × map). The approved "OSM dated-boundary seed" of 0.8
was pulled forward: the artifacts are 0.5 row E and the tracked-feature history is 0.6 row B (Q105 = a, Q106 =
a), so what 0.8 owes the map is completion, not a seed. Row B is where the lanes reach the breadth the sheet's
release statements end at (Q106/Q107/Q108 "0.7–0.8") and where the KPI bars are set from recorded values (Q1017
= a — measured first, never set before a release has recorded values). **No target date** (Q110 = c). Because
0.9 freezes features and schema (Q102 = a), **this is the last release in which a schema change may be
non-additive** — every migration after `v0.9.0` is additive by ruling.

**How a row closes:** a named artifact; `not-measurable-here` where the sandbox cannot measure; Chromium +
the maintainer's click-through (Q1128 = a).

**Entry.** `v0.7.0` tagged.

---

## 1. The board

| # | Row | Owner | Origin | Status |
|---|---|---|---|---|
| A | Conflict monitoring (keyless) and the 360° dossier over one entity | session | V1 §3/§4.4 + the dossier (ruled 2026-09-07) · brief `S08-01` | **OPEN** |
| B | Lane completion: the wiki / OSM / law lanes at their 0.8 breadth; KPI bars set from recorded values; Help ×12 finished | session + operator (the runs that record the values) | ruled (Q106, Q107, Q108, Q1017, Q1122) · `S08-02` | **OPEN** |
| C | The app-wide one-model decision (keep one model, or the specialisation bench's answer) — taken BEFORE this release opens | maintainer | ruled 2026-09-15 (register D8) — a decision, not work; the 0.7 exit clause names it | **PENDING — before 0.8 opens** |

**The entry (ruled 2026-09-15, register D8).** 0.8 opens only once row C's decision exists — the maintainer's
word on the app-wide model (one model stays, or the bench's answer), taken with whatever models exist by then
(«new models might come up and change what's best for the user»). Not a session's call.

**The exit.** `v0.8.0` is tagged when rows A–B are CLOSED on named artifacts, the i18n gates and whole-tree
guards are green, the release notes carry the no-telemetry re-check (Q111), **and the schema is in the shape
the beta freezes** (row B's last clause). This is the gate that decides whether 0.9 is a beta or another alpha:
a lane that has not reached its breadth by the 0.8 exit is either cut from the beta scope (recorded in
`POST_1.0_BACKLOG.md`, Q118) or delays it — the maintainer's call, made in §3 with the numbers.

---

## 2. The rows

### Row A — Conflict monitoring and the 360° dossier · V1 §4.4 + the dossier · OPEN

**What it must demonstrate.** The conflict / defense vertical keyless through the vertical pattern (V1 §4.4,
OpenSanctions removed); the dossier surface composing press, Wikipedia, law, Places and statistics over one
entity of the 0.5 spine — the 1.0 bar is V1 §8 item 4: "from any Lead / keyword / search → the dossier joins ≥
6 rails (news, wiki, laws, stats, events, map + any vertical) with evidence trails and signed-evidence
export". The map rail is the OSM lane's Places (0.5 row C/D), the law rail the evolution surface (0.5 row G),
the wiki rail the lane (0.4 row P). **Closes when** one real entity's dossier is shown joining ≥ 6 rails with
each rail's provenance and caveat visible (the informed-consent non-negotiable), the signed-evidence export
of that dossier verifies, and the surface is Chromium-verified + click-through. Brief `S08-01`.

### Row B — Lane completion and the KPI bars · ruled (Q106, Q107, Q108, Q1017, Q1122) · OPEN

**What it must demonstrate.** The OSM lane at "more countries" (Q106), the law lane at "the rest of the
world + subnational" (Q107; the Q903 CONFLICT resolved by then in `RELEASE_0.7_GATE.md` §3), the Wikipedia lane
with its coverage report per edition (Q108) and the walk's measured depth (0.5 row F); each lane's coverage /
freshness resolver has recorded values across at least one release, so **the KPI bars are set now, from those
values** (Q1017 = a — V1-6: measured first); Help's body ×12 finished (Q1122 = b; 0.6 row E's staging); and the
schema audited for what the beta freezes (Q102 = a: features + schema, only additive migrations after 0.9.0,
the backup format, the consent model) — every column or table the lanes still expect to add lands here or is
declared additive. **Closes when** the KPI board shows each lane's bar beside its recorded values with the
method on hover (premise, 2026-09-15: today the "board" is the JSON snapshot `/api/diagnostics/kpi` plus the bundle
member — no static file reads it, grep-verified; WHERE the bar renders is a placement NOTE for the maintainer,
`S08-02` §6, not a ruling), the Help coverage reads 12/12 on every document, and a written schema-freeze audit lists the
tables and the migrations after which only additive ones follow (its facts are generated, 2026-11-19: `scripts/schema_audit.py` writes `docs/product/SCHEMA_FREEZE_INVENTORY.md` from the models, the Alembic chain, the raw DDL and the format identifiers, and `tests/test_schema_audit.py` reddens while the file and the code disagree; the freeze point and the additive declarations stay the audit's judgement; that judgement is ruled R755 (2026-11-20) and written in `docs/product/SCHEMA_FREEZE_AUDIT.md`, whose list `tests/test_schema_freeze_audit.py` holds to the models by name). **Operator:** the runs whose values set the
bars. Brief `S08-02`.

### Row C — The app-wide one-model decision · ruled 2026-09-15 (register D8) · PENDING before 0.8 opens

**What it must demonstrate.** Nothing built: a decision recorded in `RULINGS_INDEX.md` and `OPEN_QUEUE.md` — whether
the one ruled app-wide model stays, or the multi-model specialisation bench's answer replaces it — taken by the
maintainer before 0.8 opens, with the models available at that time. Whether the bench RUNS before it (0.5, as
Q1142 = a said) or is skipped (as D8's «Wait» says) is `RC04`'s question; the decision is owed either way.
**Closes when** the ruling is recorded with its date. **Owner: the maintainer.**

**RC round 2026-09-15 — BLANK, so the round's §0 rule applies and nothing here is resolved.** `RC04` came back blank → **ASSUMPTION
(a): no specialisation bench runs in 0.5, so this decision is taken WITHOUT bench numbers behind it.** The
register's D8 side takes §0's later-channel default over Q1142 = a (run the bench in 0.5), whose own reasoning
— «new models might come up and change what's best for the user» — is why the measurement is not commissioned
in advance. This row is unchanged in owner, timing and status: still the maintainer's, still PENDING before
0.8 opens, still a decision rather than work. What the assumption fixes is only the evidence it arrives with,
and the CONFLICT with Q1142 stays recorded on both rows. Writing `b` at `ANSWER RC04` would commission the
bench in 0.5 as a measurement only and hand this row numbers; writing `c` would move the decision itself into
0.5 and retire this row.

---

## 3. Amendment log

| Date | Change | Source |
|---|---|---|
| 2026-09-15 | Board created from the answered roadmap sheet (Q112 = a); the V1 vertical carried; the OSM seed recorded as pulled forward to 0.5/0.6; the schema-freeze clause written from Q102 = a | maintainer (answer sheet) · rows written by the session |
| 2026-09-15 | **Premise correction from the brief-writing pass (row B):** `grep -rn kpi src/static/` finds nothing — the KPI board is `src/monitoring/kpi.py`'s snapshot served at `/api/diagnostics/kpi` and the diagnostics bundle member; the row's "shows each lane's bar … on hover" presupposes a rendering surface that does not exist at `bebcef4`. The row now says so; the surface's placement is listed in `S08-02` §6 as a NOTE the maintainer owes, never decided by the session. No ruling changed. | session (`S08-02` §2, hand-verified) |
| 2026-09-15 | **Row C ADDED — the app-wide one-model decision, owner: the maintainer** (register D8, 2026-09-15 15:17Z: «wait for the app wide one model ruling, new models might come up and change what's best for the user. Wait. Mark that we need the decision to be made before version 0.8 r»). A decision, not work; the 0.7 exit clause names it. Its CONFLICT with Q1142 = a (the bench in 0.5) is `RC04`'s. | maintainer (the register, 2026-09-15) |
| 2026-09-15 | **The RC confirmation round came back UNANSWERED — 0 of 22 `ANSWER` lines carry a letter — processed per its own §0.** Effect on this board: row C — `RC04` ASSUMPTION (a), the decision is taken without a 0.5 bench behind it; owner, timing and status unchanged (the maintainer's, PENDING before 0.8 opens). The CONFLICT with Q1142 = a stays recorded on both rows. **No row changed status.** | maintainer (the round, left blank) · §0's blank rules applied by the session |
| 2026-09-29 | **`RC12` = c: raw poll data (questions verbatim, results readable directly, leading questions flagged) is placed in 0.8**, with the maintainer's note: «this needs a careful approach, as most polls data are, unless I'm mistaken, private or confidential». No row is opened yet; `docs/FUTURE_DEVELOPMENTS.md` §Poll analysis's rewrite is owed first. **`RC11` = b:** the provisional banner above. | maintainer (project chat, 2026-09-29 19:55 UTC) · recorded by the session |
| 2026-11-19 | **Row A, session part started (Lane U, row 178; R747).** R747 extends R409 to this row: the 2026-09-07 V1 rulings are its default until `RC11` = b's round overrides them, and UCDP comes through its keyless versioned download files (the API only if an operator probe shows it keyless). Shipped so far: the pure UCDP GED/Candidate parser, fatalities as low/best/high ranges (PR #2137); the dossier's signed-evidence export, the 0.5 seed's dossier carried in `manifest.dossier` under the existing signature with the rails it carries and does not, and the licence lines that apply (PR #2139). **Correction:** this board's exit line on OSM rows and brief S08-01 still read Q823 as blank; it was answered (a) on 2026-09-29, so OSM-derived rows leave the machine with OSM's credit and the ODbL share-alike line. **Row A stays OPEN:** the ≥ 6 rails, the conflict store and fetch, and the operator's licence fetches and click-through remain. | planner ruling R747 · recorded by Lane U |
| 2026-11-19 | **Row A, the dossier reaches nine joined rails for a country (Lane U, row 178, PR #2140).** When the item is a country (a Place of OSM kind `country` carries it, and every such Place names the same country), statistics, climate, agenda and elections join beside news, Wikipedia, law, Places and the map: series are named with their periods and dates, never a value; an election keeps its date tier and caveat visible. A city's item joins none of the four and says why. S3's rail-availability counter is in the payload and the export. **Row A stays OPEN:** the entry points from Explore, a keyword and a Lead; one real country's dossier shown with ≥ 6 rails having rows, Chromium-verified and clicked through; the conflict store and fetch; the operator's licence fetches. | Lane U |
| 2026-11-19 | **Row A, the dossier's entry points and S3's counter in the Diagnostics zip (Lane U, row 178, PR #2145).** DESIGN NOTE (the brief leaves the placement to the PR): the button sits beside the thing that names the item, never as a main tab. A keyword already resolved to one QID carries a **Dossier** button next to its QID (every keyword list that draws the QID); an Explore search whose words name exactly one Wikidata item adds one line to the result count with its id and the button (boolean syntax, field filters and wildcards are never asked; a search naming no item adds nothing); a Lead card's back face carries a **Dossier** button among its actions, resolved through the ring table only when pressed, and a name with several items lists them to pick from rather than guessing. All three open the one dossier dialog, local reads only. S3: `dossier-rails.json` in the Diagnostics zip counts each dossier opened in this process (which joined rails had rows, which had none, which were not joined and why), with method and n, a per-rail tally over every opening, and never the item's id or label. **Operator FYI (not blocking a session PR):** one real country's dossier with at least 6 rails having rows, and its signed-evidence export verified. **Row A stays OPEN:** the rails as subtabs; that real dossier Chromium-verified and clicked through; the conflict store and fetch; the operator's licence fetches. | Lane U |
| 2026-11-20 | **Row A, the dossier's rails as subtabs (Lane U, row 178, PR #2161).** The dossier stays a dialog, so invariant #22c (analysis inside Explore) is untouched; inside it, ONE `ooSubtabs` strip (invariant #18, no inline handler) carries Overview and then each joined rail in the server's order (kept, per the planner). A rail without rows keeps its tab and says "none here" on it. Every rail panel opens with a visible line naming where its rows come from, and the method and the caveat sit below every panel, so no subtab hides them. A language switch keeps the open tab. **Row A stays OPEN:** one real country's dossier Chromium-verified and clicked through; the conflict store and fetch; the operator's licence fetches. | Lane U |
| 2026-11-20 | **Row A, the dossier's corpus rails list their rows (Lane U, row 200, PR #2174).** S2's «each rail shows its own store's rows … evidence trails per item»: the news, Wikipedia and law rails showed a count only. Each now lists its newest joined articles, at most 24, newest first and undated last, opening the local reader first (invariant #6), with the source, the date and the routes the article joined by, named and never weighed; the count stays the whole count and the rail says how many rows are not listed. Row A stays OPEN: the real entity's walk and the conflict vertical remain. |
| 2026-12-18 | **Row A, S08-01 S1: UCDP into a store (lane C8, row 1149, PR #2724).** GED (final) and Candidate (preliminary) load into `conflict_events` / `conflict_datasets` (additive, no stage or indexer bump) through a consented keyless fetch from `ucdp.uu.se` (one fixed file per dataset, robots first, kill switch, no fallback; the token-gated API host is never contacted) or the import of a downloaded file (airplane-safe). A newer release replaces the held one only once fully read; restore carries a live release where none is held. The operator's networked check of the host and files is on Plan's FYI list and does not block. S2 (the conflict rail in the dossier) and S3 (diagnostics) follow as rows 1150 and 1151. | coordinator ruling 2026-12-18 (seven conditions, R1087) · lane C8 |
| 2026-12-18 | **Row A, S08-01 S2 and S3: the conflict rail and its K13 block (lane C8, rows 1150 and 1151).** A country's dossier joins UCDP's conflict events by the country code the load derived, GED and Candidate apart, deaths as low/best/high sums with the events lacking a figure counted, each release's version, load date and licence line visible, the caveat visible; the dossier evidence file carries UCDP's line. Chromium-walked on a seeded France in English and French. K13 reads a per-dataset load record (no bar). **Row A stays OPEN on operator steps:** one real country's dossier with at least 6 rails having rows, its signed export verified, and the networked UCDP check. | lane C8 |
| 2026-12-18 | **Row B, S3: lane breadth recorded as it stands (lane H8, row 1164).** The three lanes' reach as the shipped build measures it on a fresh install, and what a real machine has recorded, are in the subsection below. **No breadth run is recorded for any of the three lanes:** the 0.6.1 open items 5, 9 and 10 and the 0.7 operator parts (rows B and C) have not been run, so every "reached on a real machine" cell reads *not recorded*, and the KPI bars of S2 have no values to be set from (Q1017 = a). Nothing is cut or delayed here: that call is the maintainer's, made with these numbers. **Row B stays OPEN.** | lane H8 (row 1164) |
| 2026-12-18 | **`RC12`: the poll note is ruled and its first data row may open (lane H8, row 1166).** The coordinator ruled the four points of `docs/FUTURE_DEVELOPMENTS.md` §Poll analysis (scope as written; Eurobarometer first, its host, terms, robots file and licence before any network code; structural flags first, no wording list and no score in 0.8; shown only in the Agenda's elections view and a country dossier's elections rail) and limited the first slice to an offline import of a small file format of the app's own plus the structural flags, with no fetch. The Eurobarometer host facts could not be read from the build sandbox and stay unverified. Nothing poll-shaped is on main yet; the ruling's register number comes from Plan. | coordinator (autonomy grant) · row written by the session |
| 2026-12-18 | **Row B, the KPI bars' surface and the schema re-audit (lane K8, rows 1156/1157, PR #2722).** The surface the 2026-09-15 premise said did not exist is now Settings → Diagnostics (R1085: «Measures and their bars», one GET on a click, the method on hover); the System tab's panel (R751(c)) stays. The bar mechanism holds a number only with its recorded run's provenance (`kpi._BARS`, self-test `bars_only_from_recorded_runs`) and is EMPTY: no release has recorded the lane values, so no recorded bar is set (Q1017 = a); a measure the V1 board already judges against a stated target shows that target, as the System tab does and the row stays OPEN on the operator's runs. S5: `SCHEMA_FREEZE_AUDIT.md` §2b re-audits everything after `d8d5d6a06` (additive or derived except the R1034 boot floor steps, ruled with the cleared values kept, and the library-part finding K8-1; `alembic check` clean) and carries two proposals the coordinator ruled the same day (K8-1 approved as gate row 1081.19 with conditions; K8-2 approved as wording, written into §1). | session (lane K8) |
| 2026-12-21 | **Row B, S4: Help ×12 back in step with the English (lane F5, rows 1167–1169).** Coverage read 12/12 by heading skeleton, but a section-by-section count of code spans, list items, table rows and paragraphs found every translation of the user manual saying less than the English in 9 to 11 sections, and the quick start in one; English-only commits of 2026-11-14 to 2026-12-16 had skipped them. All eleven are brought up to the English, with the Help changes main landed in English only up to 2026-12-24, AI-written as before (R721), and `tests/test_help_docs_in_step.py` now fails when a translated section lacks a code span, code-fence line, list item, table row or paragraph its English section has (not a sentence inside a paragraph; the two Opus reads covered prose). The S4 "live locale switch recorded" part is not done here. **Row B stays OPEN.** | lane F5 |

### Row B, S3 — lane breadth as recorded on 2026-12-18 (row 1164)

Measured on `main` at `1306e89` in the build sandbox, on a fresh install with the shipped catalogues: the law figures
come from `law_coverage_report` (the same report the Diagnostics file carries as `law-coverage.json`), the OSM figure from
`src.osm.picker.extract_for` over the 249 ISO 3166-1 codes of `src/catalog/countries.py`, the Wikipedia figure from
`src.wiki.languages.all_languages`. A fresh install tracks nothing by design, so the "tracked" counts below are 0 by
construction and say nothing about the maintainer's machines. The last column is what the repository holds from a real
machine; *not recorded* means no run came back, not that a run failed.

| Lane (ruling) | Breadth the ruling names | What the build reaches, fresh install | Recorded from a real machine |
|---|---|---|---|
| OSM (Q106) | «0.7–0.8 widen to more countries» | 248 of 249 countries can be chosen in the picker, each through its continent's extract (Russia is published as its own extract, which the catalogue does not list yet). Each cut records its size, reader, seconds, kept objects per kind and machine kind (rows 1013, S07-02 S1/S3); the street view's frame budget is measured in the sandbox only (0.7 row B). | *Not recorded.* No real cut's figures, no applied daily change file (0.6.1 item 5) and no second or third country (0.7 row B's operator part) have come back. |
| Law (Q107) | «the rest of the world + subnational» | Floor (140 countries of the twelve languages): 111 verified but not yet tracked, 28 unverified, 1 with no eligible source. Rest of the world (110 countries): 46 verified but not yet tracked, 10 unverified, 54 with no eligible source (47 of them still to research, 7 with no permanent population). Subnational (5 families, 130 jurisdictions): 0 verified, 34 unverified, 96 with no eligible source; 8 candidate sources, robots and licences unread. Official enumerations: 39 dated counts for 32 countries. | *Not recorded* for 0.8. The seed list's live verification (0.6.1 item 9) and the subnational live check and first real ingest (0.7 row C) have not been run. The 0.6.0 line's «5 tracked» was a figure from the machine the change was built on (row 1075), not a breadth run. |
| Wikipedia (Q108) | «the coverage report per edition» + the walk's measured depth (0.5 row F) | The per-edition report is built (the twelve editions first, then any other the lane holds); 147 editions are known to the edition picker. The page walk is off by default, and without it each edition's total reads «not read». | Partly. The 0.5 row F log of 2026-10-06 (#1314) read the 72 h clause as met on 11 of 13 machines; the walk's depth on real rows and the twelve-edition report from a real run (0.6.1 item 10) are *not recorded*. |

**Short of breadth, for the maintainer's cut-or-delay call (§1's exit):** none of the three lanes can be shown at its 0.8
breadth from recorded values today. The build reaches the breadth named above on fixtures and on its catalogues; the runs
that would show it on a real machine are the operator steps listed in `RELEASE_0.6_GATE.md` §1c (items 5, 9, 10) and
`RELEASE_0.7_GATE.md` rows B and C. Each comes back through the Field data button and its read-back script.

---

## 4. Not in this gate

- **Everything post-1.0** — written down at 0.9 in `POST_1.0_BACKLOG.md` (Q118 = a), each item citing its
  ruling: all-twelve-edition full text (V1-9 un-gated it from 1.0), rosters + poll Tier-2 (V1-8), case law
  (Q929), bills and drafts (Q902 note), subnational law beyond what 0.7 reached.
- ~~**Anything that lets OSM-derived rows leave the machine** — waits on Q823 ⛔; if still blank at this exit,
  the beta ships with OSM data inside the machine only and the freeze list says so.~~ Q823 was answered (a) on
  2026-09-29: OSM-derived rows leave the machine with OSM's credit and the ODbL share-alike line (corrected
  2026-11-19, the amendment log).
- **The version flip to `0.8.0`.** It follows the `v0.7.0` tag, mechanically.
