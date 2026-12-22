# Release gate — v0.6.0 · Elections + climate (keyless), plus breadth

> **PROVISIONAL ON THE V1 ROUND (`RC11` = b, 2026-09-29).** The maintainer re-opened all nine V1 rulings of
> 2026-09-07 (V1-1..V1-9): every row of this gate that cites a V1 ruling is provisional until the detailed V1 round
> is written and answered. V1-4 is already answered: PubMed BULK over the API («pubmed bulk prefered over API»).

**Status: CLOSED for the `v0.6.0` tag, with named 0.6.1 open items (§1c, §1d; R952). The version was set to `0.6.0` on 2026-12-10; the tag is the maintainer's to push.** Written 2026-09-15 from the answered roadmap sheet. Since 2026-12-03 (R952) the operator steps of rows A to D are 0.6.1 open items: see 1c and 1d. The checkable inventory for closing the
`0.6` cycle, written now because the maintainer ruled the gate files for 0.4–0.9 are written together from the
answered sheet ([`docs/design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md`](../design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md),
indexed in [`docs/ledger/RULINGS_INDEX.md`](../ledger/RULINGS_INDEX.md); Q112 = a, Q1204 = a).

**What is ruled here and what is not.** The theme and the two verticals are the approved V1 train's
(`V1_PATHWAY_2026-07-14.md` §3 with the four amendments of 2026-09-07: climate survives keyless without FIRMS
and OpenAQ; elections ships its CALENDAR as the 1.0 bar, rosters and poll Tier-2 post-1.0). The breadth rows
(B–D) are ruled by the sheet's release statements (Q106, Q107, Q108). Anything marked *proposed placement* is
the planning session's sequencing, not a ruling. No ⛔ question lands here; ~~**Q823 (ODbL)** still governs
whether any OSM-derived row may leave the machine~~ (**Q823 = a**, 2026-09-29: OSM-derived rows may leave the machine
with OSM's credit and the ODbL share-alike line, Q1008; see the `0.5` gate). **No target date** (Q110 = c).

**How a row closes:** as the `0.3`/`0.4` gates say — a named artifact; `not-measurable-here` when the sandbox
cannot measure the bar; the verification bar is Chromium + the maintainer's click-through (Q1128 = a).

**Entry.** `v0.5.0` tagged; the substrate and the lanes of 0.4–0.5 running; the OSM seed (0.5 row D) in the
tree.

---

## 1. The board

| # | Row | Owner | Origin | Status |
|---|---|---|---|---|
| A | Elections + climate, keyless — the approved verticals, plus the four docket rulings that feed them | session + operator (a networked directory build) | V1 §3/§4.3/§4.5 (ruled 2026-09-07) · Q1133, Q1134, Q1147, Q1153 · brief `S06-04` | **CLOSED at the tag** as built and fixture-tested; its operator steps are 0.6.1 open items (§1c) |
| B | OSM change tracking: daily diffs applied, tag-level change rows, the trend surfaces 2–6, the geography axis | session + operator (daily diffs) | ruled (R16; Q106, Q812 🔒, Q813, Q815 · 2–6, Q816, Q824) · `S06-01` | **CLOSED at the tag** as built and fixture-tested; its operator steps are 0.6.1 open items (§1c) |
| C | Laws: breadth to the language coverage floor — the seed list verified live, treaties as `INT`, EuroVoc topics, the SKOS thesauri | session + operator (live verification per source) | ruled (R15; Q107, Q911, Q912, Q913, Q930, Q1146, Q902 · d) · `S06-02` | **CLOSED at the tag** as built and fixture-tested; its operator steps are 0.6.1 open items (§1c) |
| D | Wikipedia: the coverage report per edition; every located datum in any indexed content onto the map | session | ruled (R12, R17; Q108, Q723, Q819 · 4) · `S06-03` | **CLOSED at the tag** as built and fixture-tested; its operator steps are 0.6.1 open items (§1c) |
| E | Help's body translated ×12 — the first tranche | session | ruled (Q1122 = b); *proposed staging* 0.6 → 0.8 · `S06-05`; native review dropped (R721) | **CLOSED** (R721, 2026-11-14) |

**The exit.** `v0.6.0` is tagged when rows A–E are CLOSED on named artifacts (row E at its stated tranche),
the three i18n gates and the whole-tree guards are green, and the release notes carry the no-telemetry
re-check (Q111). The intake's exit rows are kept: the elections coverage floor at CALENDAR scope; laws tracked
in all twelve UI languages — or, per country, the gap stated; the OSM vintage stated on every map; a contested
border rendering as contested.
**One tag condition (R418).** No release tag is cut between the merge of the re-index PR that adds the `article_www_stamps` line to the restore registry in `src/backup/merge.py` (classified as not carried) and the merge of WAL's carry that follows it immediately, so no tagged build holds the table without its carry (R415).

### 1c. The 0.6.1 open items (R952, 2026-12-03)

R952 applies R187 to this gate: a step that only the maintainer can do (a networked run, a live check of a source, a click-through on a real install) is a 0.6.1 open item and does not block the `v0.6.0` tag. Each item below is such a step. None has been run. The Field data button is at Settings > Advanced > Diagnostics log > Field data.

1. Row A, climate from the real hosts: in the Climate tab press Fetch once on each of the six datasets (GHCN-Daily station `USW00094728`), then press Field data once; read back with `python3 scripts/climate_readback.py FILE`.
2. Row A, elections snapshot: with the internet on run `python scripts/generate_wikidata_elections.py -o configs/elections_snapshot.json`, then press Field data once; read back with `python3 scripts/elections_readback.py FILE`, and regenerate the coverage report.
3. Row A, statistics directory: a networked run of `python scripts/stat_news_check.py --online --out stat-news-check.json`; a person confirms each proposed news page; a session writes the confirmed rows, and the verified count moves from 0 beside the total.
4. Row A, the two documented shapes checked live: open the four AR6 SPM links and confirm paths and approval dates; compare one live Open-Meteo archive answer with the documented shape (the `check_upstream` lines of `ipcc-ar6-spm-catalog` and `open-meteo-archive-shape`).
5. Row B, a real day-over-day change and its cost: on a country ingested from a real extract, press "Update with the daily files" once at least two days after the extract's date (the files do not apply on their own), then press Field data once; read back with `python3 scripts/osm_change_files_readback.py FILE` (the file's own timestamp, tag-change counts above 0, bytes and seconds per file).
6. Rows A to D, the person's click-through of the built surfaces (Q1128 = a), the ranked table beside each OSM choropleth among them.
7. Row C, a real treaty: six UN Treaty Collection URLs for one treaty, in ar, en, es, fr, ru and zh, with the robots and licence look; a session then declares the six rows and records the run.
8. Row C, the topic measurement: read the EuroVoc licence on the publisher's page, run `python scripts/thesaurus_build.py --source <file> --vintage <YYYY-MM-DD> --license "<licence as read>"` then `python scripts/topic_sample_measure.py`; send back the file the build names on its last line and the measure's output. Optional: confirm Wikidata P5437 for the other seven languages.
9. Row C, the seed list verified live (reachability, robots, licence, format per row), then one Field data press read back with `python3 scripts/law_coverage_readback.py FILE`. Optional: the UN WPP 2024 upload, which orders the floor by population (R679).
10. Row D, the twelve-edition report and a located count above 0: ingest one OSM country, turn on the Wikipedia page walk in Settings (it is off by default, and without it every edition's total reads as not read), let the Wikipedia stream run for a day on the followed editions, press Field data once; read back with `python3 scripts/wiki_coverage_readback.py FILE`. A count of 0 keeps the item open with that reason.

Items 1, 2, 5, 9 and 10 come back through one Field data press each, and one press can serve all five.

### 1d. How each row stands at the tag (R952)

Read on main at `940a9896a` on 2026-12-03, clause by clause, twice and independently: for the clauses of rows A to D the code and a test that exercises it were opened and read. No test was run for this table, so "built, with fixture tests" means the tests are on main and were read, not that they were run here. A row heading below that still reads OPEN names a row whose remaining clauses are its 0.6.1 open items, plus the session work named in its cell (rows A and B).

| Row | Stands at the tag | 0.6.1 open item |
|---|---|---|
| A | Built, with fixture tests on main (PRs #1773, #1828, #1829, #1848, #1935, #1947, #2084, #2177, #2221, #2227, #2229; AR6 #1759, #1804; Open-Meteo #1760). The coverage report is `docs/product/elections_coverage_2026-11-13.md`: 140 floor countries, 122 with no entry on the curated list | Items 1, 2, 3, 4; and docket row 784 for the floor countries the snapshot leaves without an entry |
| B | Built, with fixture tests on main, (PRs #1712, #1718, #1720, #1725, #1728, #1730, #1735, #1736, #1738, #1946, #2225, #2238, #2239, #2246, #2668); the re-baseline is wired since #2668 (docket row 783): when the daily files no longer reach back, the update job cuts the country again from the region's finished map download, publishes the days between as a retention gap and says so (Places line, task manager, trends lead); without a finished download it asks for one; tested through the job on fixtures, not against the real mirror; the Chromium walk of 2026-11-13 is recorded in #1946 and its files are not in the repo | Items 5, 6 |
| C | Built, with fixture tests on main (PRs #1710, #1717, #1945, #1959, #2083, #2228); the treaty on synthetic fixtures; the topic measurement prints `not-measured` until a thesaurus is built | Items 7, 8, 9 |
| D | Built, with fixture tests on main (PRs #1706, #1948, #2218, #2223, #2230; walk `docs/audit/map-marker-titles-r268-2026-11-21/`) | Item 10 |
| E | Closed 2026-11-14 (R721) | none |

What this table does not say: that the elections data covers the floor (the coverage report counts 122 of 140 floor countries with no entry on the curated list, and item 2 may not close all of them); that a real treaty, a real thesaurus or a real day-over-day OSM change has been through the code (fixtures only, items 5, 7 and 8).

---

## 2. The rows

### Row A — Elections + climate, keyless · V1 §4.3/§4.5 + Q1133, Q1134, Q1147, Q1153 · OPEN

**What it must demonstrate.** The elections vertical at the 2026-06-15 design's CALENDAR scope: sourced
calendars, **coverage floor = every language-covered country** (`configs/language_countries.yml`, the same floor
Q912 names for laws), the three-tier scheduled / window / projected date-confidence model, snap-election
freshness stated as a gap (V1-3 removed ElectionGuide). The climate vertical keyless: ONI · USGS quakes · OWID
· GISTEMP · NSIDC · GHCN-Daily, with FIRMS and OpenAQ **out**, not deferred (V1-1). From the sheet's docket
answers: IPCC AR6 Summaries for Policymakers first, `pypdf` acceptable (Q1133); the Open-Meteo layer —
temperature and precipitation first, 1991–2020 baseline, soil moisture later (Q1134 — an external, consented
call named in `SECURITY.md` and the popup hover per Q1001/Q1002); the official-statistics directory built by a
networked session with `news_url` per agency verified live, toward the ~152 agencies (Q1147); intensive
indicators population-weighted with the weighting disclosed on the figure (Q1153). **Closes when** the
elections calendar covers the floor with each country's tier stated (a coverage report as the artifact), the
climate series render from real fetches through the consent gate with their freshness diagnostics (V1's
per-vertical freshness), the AR6 and Open-Meteo lanes have registry entries and disclosure lines, and the
directory's verified count is recorded beside the total. **Operator:** the networked directory build; the
maintainer's own runs where the sandbox's egress refuses a host. Brief `S06-04`.

**RC round 2026-09-15 — BLANK, so the round's §0 rule applies and nothing here is resolved.** `RC08.4` asked where register ruling
**G3** (the bloc-roster networked session — the registry stays EMPTY until it runs, because a partial roster
is more dangerous than none) lands. Blank, so its stated default is a labelled **ASSUMPTION: (a) — this row,
beside the statistics directory of G5 / Q1147.** It places one networked session producing several hundred
dated member rows under the external-artifact registry, on the same contract as this row's other networked
acquisitions (G2's elections session, §5 step 1). The empty-until-it-runs clause is the ruling's own and is
not weakened here. No new board row; the placement is what was assumed. Reversed by writing a letter at
`ANSWER RC08.4`.

**Progress 2026-11-21 (rows 258 and 266; the row stays OPEN).** The read-back path for the operator's Wikidata election
snapshot run is on main. The snapshot states its age, and one past 90 days, or dated after today, is called stale in the
Agenda, the coverage report and the external-artifact registry (row 258). One press of the Field data button saves
`oo-field-*-elections-floor.json`, the `/api/diagnostics/elections-floor` answer with the snapshot layered in: country
codes, counts, dates, entry titles and the reasons a date is absent, no path or address. The Diagnostics zip carries the
same answer as `elections-floor.json` again, held to 200,000 bytes: it names what it cut when a large snapshot pushes it
over (the per-country entry lists first), and says so with the size written if even that does not fit.
`python3 scripts/elections_readback.py <file>` prints the snapshot's state, date, age, staleness and counts, the floor's
four states and the tier report's counts; an absent figure gives its reason, never 0. K13 reads the same age. Pinned by
`tests/test_elections_snapshot_freshness.py` and `tests/test_elections_readback_row266.py`. **Still owed (operator):** the
networked snapshot run itself, read back from the file it sends.

**Progress 2026-11-13 (PR #1935, R661 + R662): the climate half has its surface; the row stays OPEN.** The six keyless
series now have one Climate main tab, a subtab each, fetched only through the consent gate and read back offline, with
source, licence, last fetch, gaps and parse diagnostics shown per series. A re-fetch keeps every vintage (R662). Still
owed for this half: a run against the REAL hosts (the sandbox's egress refuses most of them, so it is the maintainer's
run), and the AR6 and Open-Meteo lanes. The elections calendar and the statistics directory are untouched.

**Progress 2026-11-13, second PR (R675): the rest of the row that needs no live fetch; the row stays OPEN.**
Open-Meteo: Climate → Your place compares a window with the 1991–2020 baseline for a typed place, which is rounded to
0.1 degree before it is sent, asked for through the ONE consent and kept only in the encrypted store (R675; the
`SECURITY.md` Weather row). AR6 was already shipped. Elections: the app now reads the Wikidata snapshot when the
operator's run has written one and says so when it has not; a stated election that has gone by reads as **passed** and
is never rolled forward a year (the US 2026 midterm had been shown as scheduled for 2027-11-03); and the coverage
report artifact is `docs/product/elections_coverage_2026-11-13.md` (`scripts/elections_coverage_report.py`): 140
floor countries, 7 window, 3 passed, 8 dateless, 122 missing, curated list only. Statistics directory: `GET
/api/stats/agencies` now states `directory_progress` — 29 listed, 0 news pages confirmed, about 152 planned — with
nothing added from memory. Still owed: the Wikidata networked run, the networked directory build and the real-host
climate run, all the operator's.

**Progress 2026-11-21 (row 265, R696): the real-host climate run can now be read back; the row stays OPEN.** A failed
climate fetch now leaves a trace in the unit's own fetch record (one fixed token: `kill_switch`, `robots`, `http_404`,
`timeout`, ...), beside its last successful fetch. The Field data button saves a per-dataset summary
(`oo-field-{press}-climate-fetches.json`, a few kilobytes: the publisher's host, counts, dates and tokens, no unit, path or
station), and `scripts/climate_readback.py` prints the six datasets as fetched, failed (and why) or not fetched yet, never an
unread figure as 0. The run itself is still the operator's.

**Progress 2026-11-21 (row 275, R696): the Climate tab now shows a unit's latest failed attempt; the row stays OPEN.** It
sits beside "Last fetched" as "Last failed attempt" (its date and the reason in words), never in place of the last success,
which stays shown with its values. A kill-switch refusal reads as airplane mode. A visible caveat line says that the failed
attempt changed nothing stored, or that nothing is stored yet. 19 strings, 12 languages. Pinned by `tests/climate_node_test.js`.

**Progress 2026-11-21 (row 280, R696): the simple view's Climate list marks it too; the row stays OPEN.** A dataset whose latest
attempt failed keeps its "Fetched" date and gains the stale mark (◷); its ⓘ gives the failed attempt's time and the reason in
the full view's own words (airplane mode named), and says nothing stored changed. 19 strings, 12 languages. Pinned by
`tests/simple_climate_node_test.js` and `tests/test_simple_climate_row280.py`.

### Row B — OSM change tracking and the trend surfaces · ruled (Q106, Q812 🔒, Q813, Q815, Q816, Q824) · OPEN

**What it must demonstrate.** Geofabrik daily diffs per selected extract applied to the ingested classes; if
a diff older than the three-month retention is needed, re-baseline from a fresh extract and say so (Q812 🔒 =
a); tag-level change rows as defined in 0.5 (Q813); the trend surfaces in order — 2 adoption trends of each
metadata type over time · 3 openings and closures (objects appearing / disappearing, `disused:*`,
`shop=vacant`, `opening_hours` set to closed) · 4 brand and chain footprint by country · 5 contact-channel mix
· 6 data freshness by area (Q815 — the "never seen anywhere before" feature of R16, now visible); choropleths by
alpha-3 and admin-1 on Equal Earth + the ranked table in full, the vintage stated (Q816); the daily apply inside
the online consent, the per-country cost shown before selection (Q824). Every trend states "observed since
<date>" for the tracked window and the full-history planet's prior separately (Q814 = b), never blended.
**Closes when** a tracked country shows a real day-over-day tag change on the trend surface from an applied
diff (the diff's timestamp as the artifact), the re-baseline path is exercised on the fixture, the ranked table
is canonical beside every choropleth (Chromium-verified + click-through), and the measured daily diff cost for
one country is recorded. **Operator:** the daily apply on a real selection. Brief `S06-01`.

**Session evidence, 2026-11-13 (Lane L, on fixtures; the row stays OPEN for the operator's two items).** Built on main by PRs #1712, #1718,
#1720, #1725, #1728, #1730, #1735, #1736, #1738. A Chromium walk at 1400 px and 375 px on a fixture lane (the synthetic extract re-keyed to
LU, three daily files and one re-baseline; seed and walk scripts in the project's shared folder, `osm-lane/walk-2026-11-13/`) showed:
the day-over-day change from the file dated 2025-01-12 (one place marked closed, one `disused:*` key added, one website gained) on the
trends surface; the re-baseline as a named stretch «not observed between 2025-01-12 and 2025-07-29»; the ranked table under the
choropleth for every measure and both levels; Luxembourg filled on Equal Earth; no request leaving the loopback. The walk found four
defects, fixed in the same PR: an all-zero count drew as tall sparse bars (`ooChart`); the screen-reader table under a chart labelled two
days of one month alike; the four OSM panels carried no © OpenStreetMap contributors · ODbL 1.0 line; the «changed» map measure did not
say when its window starts. **Still open (operator):** a real day-over-day change on a real selection, and the measured daily diff cost
for one country.

**Progress 2026-11-21 (rows 117 and 263; the row stays OPEN on the same two operator items).** The read-back path for the measured
daily diff cost is on main. One press of the Field data button saves `oo-field-*-osm-change-files.json`, the Diagnostics zip's own
`osm-change-files.json` member from `/api/osm/change-files` (row 117). `python3 scripts/osm_change_files_readback.py <file>` prints,
per country the daily files have touched, the files applied and what they cost: bytes fetched and seconds to fetch and to apply, as
n files measured, total, mean per file and largest. It also reads a piece set, the member out of a Diagnostics zip or the zip itself.
An absent figure prints its reason, never 0, and only counts, country codes, sequence numbers and dates are printed. Pinned by
`tests/test_osm_change_files_readback_row263.py`, including a fixture that holds reasons and no figures.

**Progress 2026-11-21 (rows 276 and 278; the row stays OPEN on the same two operator items).** The same file now carries what each
applied daily file did to tags, for the closing artifact "a real day-over-day tag change ... from an applied diff": per file and for
the country, the count of tag rows added, removed and modified and of objects created, deleted, leaving their class or with tags
changed, joined on the file's own time (row 276, PR #2238). The read-back prints them; a key, a value or an object id never reaches
the file. And the Settings OSM picker shows, once a chosen country has applied files, the size measured here (median compressed bytes
per file, how many, through which date) beside the from-memory estimate, which it replaces as the lead figure; its cadence text no
longer says the daily apply "arrives in 0.6" (row 278, PR #2239, Q824).

**Progress 2026-11-21 (row 286, R775; the row stays OPEN on the same two operator items).** Once daily files are applied, the
picker's lane cell, the map's OpenStreetMap line, the completeness heads and the object and place cards name the extract's date as
the extract's and state beside it the data time of the last file applied in an unbroken sequence from the extract (the file's own
replication timestamp, never the day it was applied here); applied files whose timestamp was not recorded read "daily updates
applied, data date not read". With no file applied every surface reads as before. All of them, the view legend, the geography and
the trends vintages read one function, `country_data_date` (`src/osm/lane_models.py`); the words claim the files were applied, never
that every object is current to that date (row 286, PR #2246).

### Row C — Laws: breadth to the coverage floor · ruled (R15; Q107, Q911, Q912, Q913, Q930, Q1146, Q902) · OPEN

**What it must demonstrate.** Floor = every country in `language_countries.yml` (official / de-facto / regional
bases all count, labelled); order = sources serving many countries first (EU, OHADA, UN / WIPO), then by
population reached (Q912); **the per-language seed list is the 0.6 verification worklist — every row verified
live for reachability, robots, licence and format before it enters a catalogue** (Q911 = a; the maintainer's
note asking whether China is missing is answered in the ledger: `zh` is a UI locale, the seed's `zh` row
lists the national law database, Hong Kong, Taiwan, Macau and Singapore, and NPC is already in
`legal_sources.yml` — and the emphasis **"incorporate China and Chinese support throughout the app; this is
important"** is a standing ruling: this row reports zh coverage separately); treaties and international
instruments in 0.6 as jurisdiction `INT` — the UN Treaty Collection in six UI languages at once, WIPO Lex
(Q930, Q902 · d); EuroVoc concepts (en/fr/de/es/pt) reached in the other seven languages through Wikidata's
EuroVoc-ID property and the keyword rings, assigned by rules, ≈ where the LLM proposes (Q913 — P5437 is FROM
MEMORY in the sheet and must be confirmed); the SKOS family adopted for topic tagging — EuroVoc + the UNESCO
Thesaurus + AGROVOC + IPTC Media Topics (Q1146, registry-tracked); the adapters follow the order Q925 ⛔
settles — ~~**still PENDING** if unruled, in which case this row builds breadth through whichever adapters exist
and records the ones it could not start~~ (**Q925 = a**, 2026-09-29, item 35 of the 37-question list:
legislation.gov.uk → gesetze-im-internet → e-Gov → EUR-Lex → LEGI). **Closes when** a coverage report lists every floor country with its
state (tracked / verified-not-yet-tracked / unverified / no eligible source) and the twelve-language tally,
the `INT` lane ingests one treaty in six languages aligned by identity (Q908), and the topic assignment is
measured on a labelled sample with the ≈ share stated. **Operator:** the live verification of each seed row
(the allowlist of 0.4 row V or the maintainer's machine). Brief `S06-02`.

**Progress 2026-11-13 (Lane K, PR #1945; R679, R680): what the session can build is built; the row stays OPEN on operator
steps.** Of the three closing conditions:
- *The coverage report* ships (PR #1710): `/api/diagnostics/law-coverage` → `floor` and the Living sources law entry place all
  140 floor countries in one of four states, with the twelve-language tally and zh on its own line. New here (R679): within a
  state, countries go by population reached, read from the operator's dated table (`configs/population_table.json`,
  `src.stats.population`, the same drop-in the UN WPP upload fills), its source and date stated in `floor.order`; a country the
  table lacks follows by code and is named. Until the table is placed the order is by code and the panel says so.
- *The `INT` lane, one treaty in six languages aligned by identity* ships on SYNTHETIC fixtures (PR #1717: six versions,
  ar en es fr ru zh, one declared identity, `.test` hosts). Owed: six operator-verified UN Treaty Collection URLs with their
  robots and licence look; WIPO Lex stays undecided (R420).
- *The topic assignment measured on a labelled sample*: the sample exists (`src/catalog/data/topic_sample_law_titles.json`,
  58 hand-labelled law titles across all twelve languages, a no-topic item in each) and
  `scripts/topic_sample_measure.py` measures it, with the ≈ share and `n` on every figure. **NOT MEASURED YET:** no thesaurus
  is built, because the licence fetch for EuroVoc (and the UNESCO Thesaurus, AGROVOC, IPTC) is an operator step and the
  sandbox's egress refuses those hosts; the script prints `not-measured` and exits 3 until then. Expected with EuroVoc alone:
  en/fr/de/es/pt are scored, the other seven are set aside as `unsupported_languages` until P5437 is confirmed. R680 (OPEN_QUEUE
  38(d)): zh and ja are now matched as substrings, every such hit ≈, one-character labels never matched.
  R690 (PR #1959): combining marks and joiners now stay in their word (a Hindi or Bengali vowel sign or virama, a Thai
  mark, an Arabic haraka never splits one; Arabic vowelling is ignored), tested per script; "one character" counts letters,
  not marks; Khmer, Lao and Burmese were unsupported until a test showed their matching works. R690 follow-up (Lane K):
  a substring hit in a language without spaces must start and end on a syllable edge (never cutting off a vowel sign, a
  stacked consonant or a vowel written before its consonant), tested on real Khmer, Lao and Burmese words, so the three are
  scored, every hit ≈; the stated limit is that syllable edges are checked and word edges are not.

**Progress 2026-11-21 (row 267; the row stays OPEN on the operator's live verification).** The coverage report the row closes
on can now come back from the operator's machine. One press of the Field data button saves `oo-field-*-law-coverage.json`,
`/api/diagnostics/law-coverage` in its export envelope (the Diagnostics zip's `law-coverage.json`), measured at 37,397 bytes on
the 140-country floor with the shipped catalogue. `python3 scripts/law_coverage_readback.py <file>` prints every floor country by
state, the order within a state and its source and date (or "by code" and why), the twelve-language tally with zh on its own
line beside Hong Kong and Macau, the many-country sources as counts, the world block and the catalogue's official counts. It also
reads a piece set, the member out of a Diagnostics zip or the zip itself. An absent figure prints its reason, never 0, and only
codes, states, counts and dates are printed. Pinned by `tests/test_law_coverage_readback_row267.py`, including a fixture that
holds reasons and no figures.

### Row D — Wikipedia coverage and located data · ruled (Q108, Q723, Q819) · OPEN

**What it must demonstrate.** Per edition: pages seen / edition total (from `siteinfo` statistics), full-text
share, last event time, gap history — in the Living sources view and the diagnostics bundle (Q723); R17 step 4:
free-text addresses in articles and wiki infoboxes located through the local OSM address index of the user's
countries (Q819, Q820), disclosed as "addresses outside your OSM countries are not located". **Closes when** the
report renders for all twelve editions from the lane's own counters (the numbers read back from the bundle
member), and a located address from a wiki infobox appears on the map with its provenance in the hover.
Brief `S06-03`.

**Progress 2026-11-18 (recorded from the code on main; the row stays OPEN on two operator runs).** Both halves are built:
the per-edition report is `src/wiki/coverage.py` (S06-03 S1 + S3), read by the Living sources view and carried in the
diagnostics bundle as a member (trimmed per R413), every figure read from rows the lane already wrote, a lane that never
ran reporting `measured: false` with its reason; the located addresses are `src/wiki/located.py` (S2, R678, PR #1948),
drawn on the map layer with their provenance in the hover (`app-map.js`). Under R678 (d), addresses in ARTICLE bodies stay
a recorded gap with its reason, so they are not owed by this row. **Still owed (operator):** the report for all twelve
editions from a real lane run, read back from a bundle; and ~~one located infobox address hovered on the map~~ (amended
2026-11-21, row 282: no screenshot is owed; see the row 282 note below for what this half rests on).

**Progress 2026-11-21 (rows 257 and 260; the row stays OPEN on the same two operator runs).** The read-back path the
first operator run needs is on main. One press of the Field data button saves `oo-field-*-wiki-coverage.json`, the lane's
counters from `/api/wiki/lane/counters`: counts, dates and edition codes only, never a title, text, address or
coordinate, and in pieces of 200 KB or less. `python3 scripts/wiki_coverage_readback.py <file>` prints the twelve editions
from it, or from `soak-window.json` out of a Diagnostics zip. A total that was not read gives its reason (R774: "the page
walk is off", or read earlier and "no longer refreshed"), a sum over editions with no figure is never printed as 0, and a
missing piece is named rather than guessed. Pinned by `tests/test_wiki_coverage_readback_row260.py` and
`tests/test_wiki_total_reason_row257.py`.

**Amended 2026-11-21 (row 282, coordinator ruling on the row 281 operator checklist; the row stays OPEN on ONE operator run).** The
operator's part of this row is one press of the Field data button after a real lane run, and nothing else: no screenshot is
owed. The hover half of the closing condition rests on two pieces of evidence, said here so neither is read as more than it is.
(1) From the real run: the located-address counts per edition in `oo-field-*-wiki-coverage.json`, printed by
`scripts/wiki_coverage_readback.py` as "located addresses: N of M found addresses located"; N above 0 shows that an infobox
address was located on the operator's machine. (2) From a fixture, not the real run: the hover carries the provenance
(address, field, page and edition, OSM object, extract date or "the extract states no date") on desktop hover and phone
long-press, shown by row 268's Chromium walk (`docs/audit/map-marker-titles-r268-2026-11-21/`) and pinned by
`tests/map_marker_titles_r268_node_test.js`. No picture of the hover on the operator's own data is part of the evidence. **Still
owed (operator):** that one run, read back: the twelve-edition report and a located count above 0. A count of 0, or a count
the file does not carry, leaves the row OPEN with that reason written beside it; it is never recorded as met. Nothing here
says the hover was checked on the operator's own data, and no release wording may say so.

### Row E — Help's body ×12, the first tranche · ruled (Q1122 = b); *proposed staging* · CLOSED (R721)

**What it must demonstrate.** The 167,022-character Help body translated ×12 (~2 M characters), AI-drafted
and flagged for native review like the GUI-gallery precedent, staged across 0.6 → 0.8 (*proposed*: the TEN
Help documents — `_DOCS` in `src/api/main.py:2558` lists ten slugs, grep-verified 2026-09-15; this row said
"eight" until then — in three tranches, the most-visited first, each tranche's coverage stated in the document's own
banner per the recorded mixed-language-document lesson). **Closes when** the tranche's documents pass the
three i18n gates run separately and a live locale switch shows them (the recorded "keys exist ≠ ×12" lesson),
with the translated-of-total figure on each document. Brief `S06-05`.

**Amended 2026-11-14 (R721, maintainer: «Drop the native review for help, and mention it has been AI
written»).** Native review of Help is no longer owed. Every Help document, in every language and English
included, opens with one visible note that it was written by AI and may contain mistakes (the reader's
banner, ×12, never behind a toggle); a translated document adds its language, the translated-of-total
figure in headings and that the English original is authoritative. Tranche 1 (22 of 22 pairs, R677) closes
the row; tranches 2 and 3 stay *proposed* for 0.7 and 0.8.

---

## 3. Amendment log

| Date | Change | Source |
|---|---|---|
| 2026-09-15 | Board created from the answered roadmap sheet (Q112 = a); the V1 verticals carried with their 2026-09-07 amendments; rows B–D from Q106/Q107/Q108's release statements | maintainer (answer sheet) · rows written by the session |
| 2026-09-15 | **Premise correction from the brief-writing pass (row E):** the Help documents are TEN, not eight (`_DOCS` in `src/api/main.py:2558`: user-manual, quickstart, ethics, governance, security, design, roadmap, architecture, contributing, changes). The 167,022-character figure is the 2026-09-08 visual audit's measurement of the RENDERED Help tab (`docs/audit/ui-visual-2026-09-08/findings.csv:127`); the documents' source is larger (`docs/USER_MANUAL.md` alone is 180,594 bytes), so the ~2 M-character ×12 estimate is a floor, to be re-measured per tranche. The serving seam exists (`docs/i18n/<lang>/<file>`, one translated draft: `docs/i18n/fr/QUICKSTART.md`). No ruling changed. | session (`S06-05` §2, hand-verified) |
| 2026-09-15 | **The 2026-09-06 register's 65 answers (rulings artifact, 15:02–16:00Z) — effects on this board:** row A — G2 `default` AUTHORISES the networked elections-acquisition session (§5 step 1 of `S06-04`) and G3 `default` the bloc-roster session (registry EMPTY until it runs; placement proposed here, `RC08.4`); G4 adds operator-curated prediction extraction from a suggested list; G7 adds the signal-keywords layer as toggleable and OFF; G5 consistent with Q1147. G6 re-states the poll idea (raw poll data, verbatim questions and results, orienting-question detection) with the version left blank — `RC12` asks it; V1-8's poll placement is in tension; not placed here by the session. | maintainer (the register, 2026-09-15) · reconciled by the session |
| 2026-09-15 | **The RC confirmation round came back UNANSWERED — 0 of 22 `ANSWER` lines carry a letter — processed per its own §0.** Effect on this board: row A — `RC08.4` ASSUMPTION (a), register ruling G3's bloc-roster networked session is placed here beside the statistics directory, the registry staying EMPTY until it runs. Reversible by writing a letter. **No row changed status.** | maintainer (the round, left blank) · §0's blank rules applied by the session |
| 2026-09-29 | **`RC11` = b: the V1 round re-opens all nine rulings**, so the rows here that cite V1-1..V1-9 are provisional (the banner above); V1-4 answered, PubMed bulk. | maintainer (project chat, 2026-09-29 19:55 UTC) · recorded by the session |
| 2026-11-04 | **Row E tranche plan, measured (E1, `S06-05` S1; PROPOSED placement per Q1122 = b, not a ruling: the maintainer may move membership).** Method: `len(text)` in characters of each served Help document on main `5f07a389f`, ten slugs from `_DOCS`, against the eleven non-English locales of `src/static/locales/` (ar bn de es fr hi id ja pt ru zh; English is the authoritative text). Sizes: user-manual 225,673 · quickstart 24,620 · ethics 27,844 · governance 4,931 · security 80,666 · design 57,726 · roadmap 97,612 · architecture 24,987 · contributing 12,062 · changes 194,108; total 750,229 characters, so the owed body is 750,229 × 11 = 8,252,519 characters (the earlier ~2 M figure, 167,022 × 12, was the RENDERED Help tab and understates the owed body 4.1 times: 2,004,264 against 8,252,519). **Tranche 1 (0.6):** user-manual + quickstart = 250,293 characters × 11 = 2,753,223 (22 of the 110 document-locale pairs). **Tranche 2 (by 0.7):** governance, ethics, security, contributing, architecture = 150,490 × 11 = 1,655,390 (55 pairs; short, user-facing and safety-relevant first). **Tranche 3 (by 0.8):** design, roadmap, changes = 349,446 × 11 = 3,843,906 (33 pairs; the plan and release-by-release log, read least). Today: 0 of 110 pairs COMPLETE; one PARTIAL draft (`docs/i18n/fr/QUICKSTART.md`: 8 headings against the English 17, served but never counted). Drafting is local-model-only and no local model is reachable in the build container, so drafting the 22 tranche-1 pairs is an OPERATOR step (the maintainer's machine); each draft's banner flags it for native review, never a merge condition. The guard is `tests/test_help_docs_translated.py` (skeleton equality per pair, exact PARTIAL listing, a per-tranche floor that may only rise, a truthful `X-OO-Doc-Lang`, mutation-checked). | session (E1, measured) |
| 2026-11-04 | **R418: a tag-timing condition on the exit.** The stage-2 stamp table `article_www_stamps` (R415) lands in two merges, the re-index PR with one registry line in `src/backup/merge.py` (cross-owner touch granted) and WAL's carry straight after; no release tag falls between them. | the coordinator session (R418) · recorded by Plan |
| 2026-11-13 | **Row E, tranche 1 drafted (R677): 22 of 22 pairs COMPLETE.** `docs/i18n/<lang>/USER_MANUAL.md` and `QUICKSTART.md` for ar bn de es fr hi id ja pt ru zh, AI-drafted by Opus workers in a build session (R677 replaces the "local model only" reading of 2026-11-04) from the English refreshed against the code in #1944. Each opens with a banner comment stating it is AI-drafted, not native-reviewed, and its coverage (124 of 124 and 17 of 17 headings); each passes `tests/test_help_docs_translated.py` (skeleton, banner, FLOOR[1] = 22, PARTIAL now empty because the 8-heading fr quick start was replaced); fenced blocks, inline code and link targets are byte-identical to the English, and in-page anchors are rewritten to the translated headings. A fidelity read compared, per language, the quick start, §1, §3.6c, §3.6d, §5.6 and three random subsections with the English; its findings (English-style digit separators in es/pt/fr/de/id/ru, "terms" read as terminology in bn/id/ja, a fail-closed rendering in es, one word in ar) were fixed before merge. Listed in `docs/product/NATIVE_REVIEW_QUEUE.md` (Help documents). A live locale switch in Chromium against a local server (2026-11-13; ja, ar, fr, de) served each language's manual with `X-OO-Doc-Lang` set, its coverage banner drawn and no raw comment; Arabic renders right to left. The row's status is left to the gate owner (the "three i18n gates" wording predates the drafts). | session (Lane J) |
| 2026-11-14 | **R721: native review of Help dropped; row E CLOSED.** The Help reader now opens every document, English included, with "This help text was written by AI and may contain mistakes." (×12), which replaced the old "Machine-drafted translation … Found a better wording? Improve it on the project page." wording rather than sitting beside it; the drafts' opening comments say "written by AI" instead of "not yet reviewed by a native speaker", and `docs/product/NATIVE_REVIEW_QUEUE.md` no longer lists Help documents. Guarded by `tests/help_banner_node_test.js` + `tests/test_help_banner.py`. | maintainer (R721, relayed by Plan) · recorded by the session |
| 2026-11-14 | **R702 built: Settings → Advanced → Safety → Database maintenance can rebuild the main library at the current storage settings** (16 KiB cipher pages, `auto_vacuum` INCREMENTAL), beside Compact. `sqlcipher_export` into a file declared at the new settings, a copy check (settings read back, `quick_check`, identical schema, equal row count per table), then the restore's swap window; the old file is kept under `<stem>.pre-rebuild-<stamp><suffix>` until the operator removes it from the panel (Q-a: no auto-removal; the free-space preflight counts it). Refused before a byte is copied without a backup answer, with nothing to change, without room, or while any other job, import, restore, folder or volume backup runs. Main library only (Q-b: the lane stores are a later PR). Not a board row: placed by Plan as a 0.6 item; the board and the exit are unchanged. Measured numbers in the PR. | session (Lane D) |
| 2026-11-17 | **Row A, register ruling G4 built (row 121): the operator curates suggested predictions in a stored IPCC SPM.** Settings → Advanced → IPCC reports → "Suggested predictions" on a stored report lists, in the report's order, every sentence carrying an IPCC calibrated likelihood or confidence term AND a future-looking word (projected, will, a year after the approval, a scenario name), with the words that matched on the row (`src/ingest/ipcc_predictions.py`, deterministic, `METHOD_VERSION` 1). The operator keeps a sentence as a prediction or sets it aside; only that decision is stored (`ipcc_predictions`, keyed by the SPM key and the sentence hash, the sentence copied from the stored report by the server, never from the caller), and a restore carries it with local winning. The short caveat is visible and the method one click away; both routes are local. The suggestion rule was checked on wording in the SPMs' shape, NOT on a downloaded SPM (the build sandbox has no route to www.ipcc.ch), so its count per report is unmeasured. The row's status is unchanged. | session (Lane F) |
| 2026-11-18 | **Gate text brought up to the rulings it predates; no row changed status.** The header and §4 said Q823 still governs OSM rows leaving the machine: Q823 = a since 2026-09-29. Row C said Q925 was still pending: Q925 = a the same day. Row A's G6 (raw poll data) was left as a tension in the 2026-09-15 log row: RC12 = c (2026-09-29) places poll data in 0.8, so it is not a 0.6 item. Row D gained its progress note. R418's window is closed: the registry classification (c9b1e6372, 2026-11-04) and WAL's carry (f34c8b34d, 2026-11-07, R415) are both on main after `v0.5.0`, so no tag can fall between them. | recorded from OPEN_QUEUE.md (the 37-question list, items 29 and 35) and git history · Lane U |
| 2026-11-21 | **Row D: the read-back path for its first operator run is named; no row changed status.** The Field data button now saves the Wikipedia coverage file and `scripts/wiki_coverage_readback.py` reads it back for all twelve editions (row 260, PR #2223); an absent edition total says why (row 257, R774, PR #2218). | session (Lane O) |
| 2026-11-21 | **Row B: the read-back path for the measured daily diff cost is named; no row changed status.** `scripts/osm_change_files_readback.py` reads the OSM change-file cost the Field data button saves (row 117) back per country (row 263). | session (Lane O) |
| 2026-11-21 | **Exit text, two rows proven (row 259): the OSM vintage stated on every map; a contested border rendering as contested.** One renderer (`ooMap`) draws every world map and its border-source legend unconditionally, pinned by `tests/test_map_vintage_r259.py`; the legend's text for every source and the contested hatch under the default worldview run as real code in `tests/map_vintage_r259_node_test.js`. Two OSM layers drew undated and were fixed in the same PR: the lane's object and cluster views (now dated per country in view) and the downloaded-region preview (its borders were credited to Natural Earth; now "Offline OSM preview, as of {date}" from the file's own header). Chromium walk, both with and without an OSM border file: `docs/audit/map-vintage-r259-2026-11-21/` (four surfaces, 28 of 28 disputed areas hatched and none attributed on each). | session (row 259) · Lane I |
| 2026-11-21 | **Row D, a located address's provenance reaches a touch reader (row 268).** The infobox-address square's hover (address, field, page and edition, OSM object, extract date or "the extract states no date") rode an SVG `<title>` child, which only a mouse reaches; on a phone, a long-press on the square showed a country's bubble instead. Every marker `app-map.js` draws (wiki pages and addresses, mentioned places, server IPs, signals, the Insights cities map) now carries its hover in a `title` attribute, so the #oo-tip bubble (invariant #17) opens on long-press too (walked in Chromium for the page and address markers; the other markers are run by the node test); `tests/map_marker_titles_r268_node_test.js` and `tests/wiki_map_layer_node_test.js` run each marker and fail on a `<title>` child. Chromium walk, desktop hover and phone long-press, before and after: `docs/audit/map-marker-titles-r268-2026-11-21/`. | session (row 268) · Lane I |
| 2026-11-21 | **Row C: the coverage report comes back through Field data; no row changed status.** The button saves `/api/diagnostics/law-coverage` and `scripts/law_coverage_readback.py` prints every floor country by state with the twelve-language tally (row 267). | session (Lane O) |
| 2026-11-21 | **Row A: the read-back path for the operator's election snapshot run is named; no row changed status.** The snapshot states its age and is called stale past 90 days (row 258, PR #2221); the Field data button saves the elections-floor answer, the Diagnostics zip carries it again as `elections-floor.json` (at most 200,000 bytes, any cut named) and `scripts/elections_readback.py` reads it back (row 266). | session (Lane U) |
| 2026-11-21 | **Row A: a catalogue that was not read is said, never counted as "every country missing" (row 273); no row changed status.** The curated `configs/world_events.yml` is read with a state (present, absent, empty, or unreadable with the error's class and no path). When it is not present, the floor's counts, the tier report and K13 give null beside that state, `/api/events` and its facets carry it, the Agenda says it in one line, and `scripts/elections_readback.py` prints it; an unparsable file no longer raises out of its callers. | session (Lane U) |
| 2026-11-21 | **Rows A and C: a language floor that was not read is said, never counted as an empty floor (row 279); no row changed status.** `configs/language_countries.yml` is read with a state (present, absent, empty, or unreadable with the error's class and no path) and never raises. When it is not present, the elections floor, its tier report, K13 and `scripts/elections_readback.py` give no floor figure beside that state (it read "0 floor countries, 0 missing"), the law floor and world reports name it, and the OSM picker and the Agenda's coverage view say it in one line ×12. | session (Lane U) |
| 2026-11-21 | **Row D: the hover screenshot is no longer owed (row 282); no row changed status.** The operator's part is one Field data press after a real lane run. The hover half of the closing condition now rests on (a) the real-run located-address counts per edition read back by `scripts/wiki_coverage_readback.py` (`located_lines`), and (b) row 268's fixture Chromium walk (`docs/audit/map-marker-titles-r268-2026-11-21/`) and `tests/map_marker_titles_r268_node_test.js`. A located count of 0 keeps the row open with that reason; nothing says the hover was verified on the operator's real run. | coordinator ruling on the row 281 checklist · Lane F (row 282) |
| 2026-11-21 | **Row B: the Field data file counts each applied file's tag changes, and the picker shows the measured daily cost; no row changed status.** Rows 276 (PR #2238) and 278 (PR #2239): counts only, never a key, value or object id; the picker's measured figure leads once files are applied, the estimate stays in the hover. | session (Lane O) |
| 2026-12-03 | **R952:** the steps only the maintainer can run become 0.6.1 open items and do not block the tag (R187 applied to 0.6). Sections 1c and 1d added: ten open items; rows A to D each read clause by clause as built and fixture-verified. **R953:** the first-bump list lands after `v0.6.0`. | maintainer (2026-12-03) · written by the session |
| 2026-12-10 | **The version flip (docket row 779 (d)).** `pyproject.toml` reads `0.6.0`; rows A to D read CLOSED at the tag in the board, in R186's sense as amended for 0.6 by R952: built and tested on fixtures, with each real-install or networked step a named 0.6.1 open item (§1c), and the row headings keep the wording of the day each row was built. R418 is met: the `article_www_stamps` registry line and WAL's carry are both on main (`src/backup/merge.py`, the carried list), so no tag can fall between them. The no-telemetry re-check and the encrypted click-through are run on the flip head and stated in the CHANGES 0.6.0 section and the PR. Tagging is the maintainer's. | lane R (docs only) |
| 2026-12-19 | **The release commit moved, the board did not.** The commit for the maintainer's `v0.6.0` tag is `cd65cb990` on the release line `claude/project-thread-vuwe55`, not the flip merge `8694026a9`: it adds the fixes for rows 1005, 1017, 1018, 1020, 1111, 1178, 1188 and 1197 and the Known lines (rows 1138, 1135/1136, 1180, the source-check memory), and main's CHANGES 0.6.0 section was made to match it in the 0.7.0 flip PR (R1017, R1074, R1089, R1097). Its full run is 50453855005 (Windows shard 3 passed on its one re-run). **For 0.6.1:** the release line carries the Windows timing flake of `tests/test_wal_reader_starvation.py` (row 1011) unless #2676's test-only change is picked onto it; main has the fix. Also for 0.6.1 (added 2026-12-21): the row 1111 follow-up (#2715, the background source check reading one source at a time, merged on main 2026-12-21 as `8e40bfd46`) is not in `cd65cb990`, so 0.6.0 ships it as a Known line; it is in 0.7.0, and a 0.6.1 picks it. | lane R |

---

## 4. Not in this gate

- **More OSM countries and self-rendered streets** — 0.7 (Q106; Q821 *proposed placement*).
- **Laws: the rest of the world and subnational** — 0.7–0.8 (Q107; Q903 CONFLICT recorded).
- **Case law, bills and drafts** — post-beta (Q929, Q902 note; `POST_1.0_BACKLOG.md` at 0.9, Q118).
- **Anything that lets OSM-derived rows leave the machine** — ~~waits on Q823 ⛔~~ Q823 = a (2026-09-29): allowed with
  OSM's credit and the ODbL line (Q1008), built by the rows that own each export; not a 0.6 row.
- **The version flip to `0.6.0`.** It follows the `v0.5.0` tag, mechanically.
