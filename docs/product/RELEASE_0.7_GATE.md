# Release gate — v0.7.0 · Medical + patents, and the widening

> **PROVISIONAL ON THE V1 ROUND (`RC11` = b, 2026-09-29).** The maintainer re-opened all nine V1 rulings of
> 2026-09-07 (V1-1..V1-9): every row of this gate that cites a V1 ruling is provisional until the detailed V1 round
> is written and answered. V1-4 is already answered: PubMed BULK over the API («pubmed bulk prefered over API»).

**Status: OPEN — the version was set to `0.7.0` on 2026-12-19 (the flip PR, R1084); rows A to C stay OPEN on the operator steps named in each row, and the `v0.7.0` tag is the maintainer's. Written 2026-09-15 from the answered roadmap sheet.** The checkable inventory for closing the
`0.7` cycle (Q112 = a, Q1204 = a; the sheet is
[`docs/design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md`](../design/ROADMAP_ANSWER_SHEET_2026-09-12_BETA_PATHWAY.md),
indexed in [`docs/ledger/RULINGS_INDEX.md`](../ledger/RULINGS_INDEX.md)).

**What is ruled here and what is not.** The theme is the approved V1 train's (`V1_PATHWAY_2026-07-14.md` §3,
ruled 2026-09-07, amendment 3: medical survives fully keyless; **patents reduces to USPTO bulk XML + CPC and
rests on one unverified fact — that check is a PRECONDITION on the 0.7 slot, not a risk to meet mid-build**).
Rows B and C are the sheet's own release statements (Q106, Q107). **Row C carries a recorded CONFLICT** (Q903
answered "a and b": option (a) ends "subnational recorded for post-beta", option (b) says "subnational from
0.7"); the row is placed at 0.7 as the reading that keeps both options' scope, and it says so — the maintainer
confirms or moves it in §3. *Proposed placement* marks the planning session's sequencing (Q821). **No target
date** (Q110 = c).

**How a row closes:** a named artifact; `not-measurable-here` where the sandbox cannot measure; Chromium +
the maintainer's click-through (Q1128 = a).

**Entry.** `v0.6.0` tagged; the OSM daily tracking (0.6 row B) running on at least one country; the law
coverage report (0.6 row C) in the bundle.

---

## 1. The board

| # | Row | Owner | Origin | Status |
|---|---|---|---|---|
| A | Medical + patents through the standard vertical pattern; the USPTO precondition checked first | session + operator (the precondition check) | V1 §3/§4.1/§4.2 (ruled 2026-09-07, amendment 3) · brief `S07-01` | **OPEN** — patents BLOCKED until its precondition is verified. The medical session part SHIPPED 2026-11-19/20 (row 173): the PubMed XML parser with its provenance and retraction classes (#2131), the `medical.db` store that keeps only what the corpus cites or the user named (#2133, R745), the consent-gated fetch held to `ftp.ncbi.nlm.nih.gov` with the gap shown (#2148, R750), the papers beside the news in the analysis's Medical papers subtab with class and notice badges and the no-advice line ×12, and the K13 medical block (#2155), the store carried and merged by a backup (#2169, which lifted R746's waiting state), and the user manual's section 3.6e ×12 (row 213). Open: the freshness read back from a real fetch on a networked machine (the sandbox's egress refuses NLM), and the patents precondition's artifact |
| B | More OSM countries; self-rendered vector streets at high zoom from the ingested roads | session + operator (downloads) | ruled (Q106 · 0.7–0.8; Q821 = b *proposed placement* here) · `S07-02` | **OPEN** — session part (the street view) SHIPPED 2026-11-19, row 175, PR #2134: roads drawn by the app from `osm.db` below a view 0.2 degrees wide, whole classes left out over the Q822 caps and named, the extract date and last applied diff in the legend, Chromium-checked in en/ar/ja on a 37,020-road synthetic grid. The frame budget is measured by `scripts/osm_street_frame_budget.py` (row 187; a synthetic grid exactly at the caps, 8,000 roads and 60,000 vertices, drawn by the app's own function in Chromium) and read back in the OSM diagnostics member's `street_view` slot, «not measured» until a run is recorded; the sandbox figure (4 vCPU Xeon, headless Chromium 153, 1280×800): a full redraw takes 93 ms at the median and 114 ms at p95 at device pixel ratio 1 (100 and 117 ms between animation frames), and 182 and 223 ms at 2 (183 and 233 ms), n = 120 each. A pan moves the drawn picture and redraws once the view is still, so this is the cost of that one redraw, not of every gesture event. Open: the operator part (a second and third country tracked, with measured figures, and the frame budget measured on the reference VM) |
| C | Laws: the rest of the world; subnational from 0.7 | session + operator (live verification) | ruled (Q107 · 0.7–0.8; Q903 = a + b **CONFLICT**; Q928) · `S07-03` | **OPEN** — placement CONFIRMED at 0.7 (R1000, 2026-12-10; §3). S2's session part is built on row 1000 (draft, held until the `v0.6.0` tag): the subnational identity, the report's subnational section, the candidates on the vetting board, one document end to end on fixtures; S3's unreached list is in §3. S1's report side SHIPPED 2026-11-19 (row 185, PR #2153, R752): the coverage report's world block places every ISO 3166-1 country off the floor, plus `xk`, with its state. The Q925 seam, `scripts/law_adapter_seam.py`, lists the verified sources waiting for an adapter. Open: the live verification per source (operator), and S2's close: one subnational source ingested end to end on a real host with its licence line (operator, after the live check) |

**The exit.** `v0.7.0` is tagged when rows A–C are CLOSED on named artifacts (row A's patents half closed OR
recorded as declined on its precondition, with the measurement), the i18n gates and whole-tree guards are
green, and the release notes carry the no-telemetry re-check (Q111). **Before 0.8 opens (ruled 2026-09-15,
register D8): the app-wide one-model decision is taken by the maintainer — «Mark that we need the decision to be
made before version 0.8» — a decision, not work, recorded as 0.8 row C; this exit does not wait for it, the 0.8
entry does.**

**RC round 2026-09-15 — BLANK, so the round's §0 rule applies and nothing here is resolved.** `RC04` came back blank, so its stated default is a labelled **ASSUMPTION: (a) — the
specialisation bench is NOT run in 0.5 and the one-model decision is taken here, before 0.8 opens.** That is
the register's D8 side over Q1142 = a, and it CONFIRMS this clause rather than changing it: the «before 0.8»
marker was recorded regardless of `RC04`, and what the assumption settles is only that the decision arrives
without a 0.5 bench behind it. The CONFLICT with Q1142 stays recorded on both rows. Separately, `RC02` ⛔
came back blank and **stays PENDING**, so the «retire the legacy single-file restore» row the amendment log
below describes as conditional is **NOT added to this board** and the restore half is kept forever as Q215 = a
commits.

---

## 2. The rows

### Row A — Medical + patents · V1 §4.1/§4.2 · OPEN, patents blocked on its precondition

**What it must demonstrate.** The medical / biomedical vertical (PubMed and beyond, §4.2) through the vertical
pattern of V1 §4.0 — a managed dataset on the versioned-source substrate of 0.4 (the intake's cross-vertical
note: "the substrate gains PubMed-style managed datasets if the 0.6 exit shows the machinery holds"), keyless,
with per-vertical freshness on the KPI board; the patents vertical only after its §4.1 precondition (USPTO bulk
XML + CPC reachable and licensed as assumed) is verified live and the result written into the gate — a
precondition that fails is a decline recorded with its number, not a slip. **Closes when** each vertical's
freshness diagnostic reads from real fetches through the consent gate, the datasets carry registry entries and
disclosure lines, and the precondition check's artifact exists either way. **Operator:** the live checks on the
maintainer's machine where the sandbox's egress refuses the hosts. Brief `S07-01`.

### Row B — More OSM countries; the streets · ruled (Q106; Q821 = b) · OPEN

**What it must demonstrate.** The lane widened to more countries (Q106 = a: "0.7–0.8 widen to more countries"),
each with its sizes and daily diff cost shown before selection (Q824) and its measured ingest recorded;
**self-rendered vector streets at high zoom from the ingested roads** (Q821 = b — *proposed placement* 0.7,
because the roads of 0.5 row D must exist first) under the Canvas 2D level-of-detail caps (Q822), never an
external tile server (Q821 (c) was not chosen), the projection unchanged (Q801). **Closes when** a second and
third country are tracked with their measured figures, and a street-level view renders from ingested roads
on the reference VM without a frozen tab at the published caps (Chromium-verified + click-through, the frame
budget measured). Brief `S07-02`.

### Row C — Laws: the rest of the world; subnational · ruled (Q107; Q903 CONFLICT; Q928) · OPEN

**What it must demonstrate.** Breadth beyond the language coverage floor — "the rest of the world" (Q107 =
a: 0.7–0.8) under the same verification tier and licence rules as 0.6 row C; **subnational law from 0.7** — US
states, German Länder, Canadian provinces, Swiss cantons, Indian states (Q903 option (b), as chosen beside (a);
Q928's own conditional — "post-beta backlog unless Q903 = (b) or (c)" — therefore resolves to "from 0.7" as
well). **The CONFLICT is recorded, not resolved:** option (a) says subnational is recorded for post-beta, (b)
says from 0.7; both were chosen. This gate places subnational at 0.7 because (b) is the more specific
statement about timing and (a)'s scope (national + supranational through beta) is preserved either way;
**the maintainer confirms or moves the row in §3 before the slice starts.** Subnational identity uses ISO
3166-2 (Q314). **Closes when** the coverage report of 0.6 row C gains a subnational section with the tracked
/ verified / unverified state per jurisdiction, and one subnational source is ingested end-to-end with its
licence line. **Operator:** live verification per source. Brief `S07-03`.

---

## 3. Amendment log

| Date | Change | Source |
|---|---|---|
| 2026-09-15 | Board created from the answered roadmap sheet (Q112 = a); the V1 verticals carried with amendment 3; row C placed at 0.7 with the Q903 CONFLICT recorded for confirmation | maintainer (answer sheet) · rows written by the session |
| 2026-09-15 | **The 2026-09-06 register's 65 answers — effects on this board:** the exit clause gains «before 0.8 opens: the app-wide one-model decision (register D8: «Mark that we need the decision to be made before version 0.8»)», recorded as 0.8 row C; if `RC02` confirms C1's «a, but wait for version 0.7», a row «retire the legacy single-file restore» enters this board (not added by the session — a ⛔ contradiction with Q215 = a). | maintainer (the register, 2026-09-15) · reconciled by the session |
| 2026-09-15 | **The RC confirmation round came back UNANSWERED — 0 of 22 `ANSWER` lines carry a letter — processed per its own §0.** Effects: the exit clause records `RC04` ASSUMPTION (a) — no 0.5 bench, the one-model decision arrives here before 0.8 opens, confirming the marker rather than changing it; and `RC02` ⛔ stays PENDING, so the conditional «retire the legacy single-file restore» row named in the row above is **NOT added** and the restore half stays. **No row changed status; no row added.** | maintainer (the round, left blank) · §0's blank rules applied by the session |
| 2026-09-29 | **`RC11` = b: the V1 round re-opens all nine rulings**, so the rows here that cite V1-1..V1-9 are provisional (the banner above); V1-4 answered, PubMed bulk. | maintainer (project chat, 2026-09-29 19:55 UTC) · recorded by the session |
| 2026-11-20 | **The board records the session work already shipped** (row 213): row A's medical session part (#2131, #2133, #2148, #2155, #2169, and the manual's section 3.6e) and row C's S1 world block (#2153). **No row changed status:** each still closes on its operator part, and row A's patents half on its precondition. | the session (row 213, from the Lane O gate scout) |
| 2026-12-10 | **Row C's placement is CONFIRMED at 0.7 (R1000):** Q903's CONFLICT is confirmed as this gate placed it — subnational law from 0.7 for the five families of option (b), national and supranational breadth kept (option (a)'s scope). The confirmation came from the coordinator under the maintainer's standing words of 2026-11-07 and 2026-12-10 («full autonomy … the roadmap to version 0.7»); the maintainer can still move it. S2's session part is built on row 1000 (draft PR, held until `v0.6.0` is tagged): the subdivision identity (ISO 3166-2, the OSM relation id as the fallback, the parent's alpha-3), the coverage report's subnational section, the candidates on the vetting board, one subnational document end to end on fixtures. The list below is S3's hand-off. | coordinator (R1000) · recorded by the session (row 1000) |
| 2026-12-10 | **Row A, session kit for the two open halves (rows 1001, 1002; lane P; merged only after the `v0.6.0` tag, R1005).** The patents precondition is one operator command, `scripts/uspto_precondition_check.py --online --out … --out-md …`, which writes this section's row with its verdict (PADX keyless / gated / inconclusive) and the CPC terms pages for a person to read; nothing patents-shaped is built. The medical retraction join (R1004) asks api.crossref.org, on a consented click, about the DOIs of the papers medical.db keeps and shows Crossref's answer beside the PubMed class with its source and date. **No row changed status:** the precondition's artifact and the live Crossref read are the maintainer's networked runs, each run only when the maintainer chooses (R893). **Operator steps.** (1) *Patents precondition (row 1001):* on a networked machine, from a checkout at or after the merge, run `python scripts/uspto_precondition_check.py --online --out uspto-precondition.json --out-md uspto-precondition.md`; it asks only the five listed USPTO and CPC hosts, reads at most the first 64 KB of one daily assignment file, and sends no key or contact detail. Send back the JSON (under 200 KB) and paste the Markdown row into this table. A `gated` verdict is a decline of the patents half recorded with its reason; `inconclusive` means run it again later, never a pass. Read the CPC terms excerpts in the JSON and say in the same row whether reuse is allowed as assumed. (2) *Live Crossref read (row 1002):* in the app, Medical tab, with papers kept in medical.db, press *Check retractions with Crossref* for a few DOIs and consent. Confirm at least one known retracted paper shows *Retraction, reported by Retraction Watch* with a date, and one clean paper shows *no retraction or notice listed*; if a known retraction shows nothing, Crossref's notices may sit under `update-to` instead of `updated-by` and the join needs a row before this half closes. Record the date and what was seen here. (3) Read Retraction Watch's terms for the records Crossref republishes and note them in the same row. | the session (lane P) |
| 2026-12-19 | **The version flip.** `pyproject.toml` reads `0.7.0`; `docs/CHANGES.md` gains the 0.7.0 section (from `docs/process/release-notes-0.7.0-lines.md`, with the early 0.8 work merged on main listed apart) and its 0.6.0 section now matches the `v0.6.0` release commit `cd65cb990`. **No row changed status:** rows A to C stay OPEN, each on its named operator steps — row A: `scripts/uspto_precondition_check.py --online` (patents) and a real PubMed fetch with the Crossref check read back; row B: a second and third country tracked with measured figures and `scripts/osm_street_frame_budget.py` on the reference machine; row C: the live robots, terms and licence check of each subnational candidate (California, New York, Bavaria and North Rhine-Westphalia first) and one regional law ingested end to end. The per-release checks ran on main's code `af8162445`: the no-telemetry ratchet and the airplane socket guard (84 tests) and the encrypted click-through (173 of 176 rows verified, the same 3 blocked as at 0.6.0). | R1084 · lane R |
| 2026-12-25 | **0.7.1, a fix release.** `pyproject.toml` reads `0.7.1`; `docs/CHANGES.md` gains the 0.7.1 section (from `docs/process/release-notes-0.7.1-lines.md`). The commit for the maintainer's `v0.7.0` tag is `3be2b5f7c` (#2807). **No row changed status:** rows A to C stay OPEN on the operator steps named in each. | the session (lane R; R1209) |
| 2026-12-27 | **0.7.2 opens on `main`.** `pyproject.toml` reads `0.7.2`; its lines are kept in `docs/process/release-notes-0.7.2-lines.md` and `docs/process/lines.d/` (`python scripts/release_lines.py 0.7.2`). 0.7.1 is tagged from a release line of its own, which is merged into `main` with a merge commit (never squashed or rebased) before the `v0.7.2` tag, so an install at `v0.7.1` can go forward to `v0.7.2`; check first with `git merge-base --is-ancestor v0.7.1 COMMIT`. The generated notes of `v0.7.2` start at `v0.7.0` and list the rows of 0.7.1 again. **No row changed status.** | the session (lane R; R1257) |

### Row C, S3 — the subnational jurisdictions not reached (R1000; for `POST_1.0_BACKLOG.md`, 0.9 row H, to cite as «Q903/Q928 as confirmed»)

Generated from the coverage report's subnational section on a fresh install with the shipped catalogue
(`src.law.subnational.unreached_markdown`; `tests/test_law_subnational.py` fails when this list and the report
disagree). No jurisdiction is tracked or verified yet: every candidate source still in play is a lead whose robots and licence are
recorded as not read (the build sandbox cannot reach the hosts), and a lead never counts as verified. A candidate that
fails R1007 (not the official publisher, robots or terms forbid automated retrieval, no sound copyright basis, or
no enacted text alone) is kept off the catalogue and listed after the
table with its reason; its jurisdictions read «no-eligible-source». «Beyond the family»
rows are the same countries' other first-level units, which option (b)'s list does not name: beyond 0.7's reach by
ruling. Members of a family still unverified or without a source at the 0.7 exit go to the backlog with this state.

| Family | State | Jurisdictions |
|---|---|---|
| us-states (USA) | unverified | US-CA, US-NY |
| us-states (USA) | no-eligible-source | US-AL, US-AK, US-AZ, US-AR, US-CO, US-CT, US-DE, US-FL, US-GA, US-HI, US-ID, US-IL, US-IN, US-IA, US-KS, US-KY, US-LA, US-ME, US-MD, US-MA, US-MI, US-MN, US-MS, US-MO, US-MT, US-NE, US-NV, US-NH, US-NJ, US-NM, US-NC, US-ND, US-OH, US-OK, US-OR, US-PA, US-RI, US-SC, US-SD, US-TN, US-TX, US-UT, US-VT, US-VA, US-WA, US-WV, US-WI, US-WY |
| us-states (USA), beyond the family | no-eligible-source | US-DC, US-AS, US-GU, US-MP, US-PR, US-UM, US-VI |
| de-laender (DEU) | unverified | DE-BY, DE-NW |
| de-laender (DEU) | no-eligible-source | DE-BW, DE-BE, DE-BB, DE-HB, DE-HH, DE-HE, DE-MV, DE-NI, DE-RP, DE-SL, DE-SN, DE-ST, DE-SH, DE-TH |
| ca-provinces (CAN) | unverified | CA-BC, CA-QC |
| ca-provinces (CAN) | no-eligible-source | CA-AB, CA-MB, CA-NB, CA-NL, CA-NS, CA-ON, CA-PE, CA-SK |
| ca-provinces (CAN), beyond the family | no-eligible-source | CA-NT, CA-NU, CA-YT |
| ch-cantons (CHE) | no-eligible-source | CH-AG, CH-AI, CH-AR, CH-BE, CH-BL, CH-BS, CH-FR, CH-GE, CH-GL, CH-GR, CH-JU, CH-LU, CH-NE, CH-NW, CH-OW, CH-SG, CH-SH, CH-SO, CH-SZ, CH-TG, CH-TI, CH-UR, CH-VD, CH-VS, CH-ZG, CH-ZH |
| in-states (IND) | unverified | IN-AP, IN-AR, IN-AS, IN-BR, IN-CG, IN-GA, IN-GJ, IN-HR, IN-HP, IN-JH, IN-KA, IN-KL, IN-MP, IN-MH, IN-MN, IN-ML, IN-MZ, IN-NL, IN-OD, IN-PB, IN-RJ, IN-SK, IN-TN, IN-TS, IN-TR, IN-UP, IN-UK, IN-WB |
| in-states (IND), beyond the family | no-eligible-source | IN-AN, IN-CH, IN-DH, IN-DL, IN-JK, IN-LA, IN-LD, IN-PY |

Candidates kept off the catalogue by R1007 (link and metadata only):

| Family | Domain | Serves | Reason |
|---|---|---|---|
| ch-cantons | lexfind.ch | all | Not the cantons' own publisher (R1007 (a)). Link and metadata only; each canton's own portal is the lead to read next. |

---

## 4. Not in this gate

- **Conflict monitoring and the 360° dossier** — 0.8.
- **Case law** (Q929 = a) and **bills and drafts** (Q902 note) — post-beta, listed in `POST_1.0_BACKLOG.md`
  at 0.9 (Q118).
- **Help's body ×12** continues (0.6 row E's staging), owed complete by 0.8.
- **The version flip to `0.7.0`.** Done 2026-12-19 (R1084: after the `v0.6.0` release commit `cd65cb990` was handed to the maintainer, not after the tag itself).
