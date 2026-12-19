# Future developments

> **What this file is for, and the discipline it keeps slipping on.** This is DESIGN INTENT — the *why*
> behind a feature, the rulings that constrain it, the questions still open. It is not a status board
> (`docs/ROADMAP.md`) and not the ledger (`CLAUDE.md`, which wins on every conflict). Its own rule is
> that shipped material is condensed to a pointer rather than carried as a stale status note.
>
> **Reality-check pass, 2026-09-07.** That rule had slipped badly: sections dated ≥2026-06-15 were still
> claiming "designed-only" for things that had been in `src/` for months. Every section below was
> re-checked against the tree and the ones that had drifted now carry a dated **Status re-check** line
> naming what shipped and where. Four embedded historical LEDGERS were moved verbatim to
> [`docs/archive/future-developments/`](archive/future-developments/) (nothing dropped — checked
> line-by-line), leaving their headings behind as pointers.
>
> **Three pairs of sections cover overlapping ground and were deliberately NOT merged** (question A4,
> option (b); (c) was refused): Wikipedia — the [2026-07-10 section](#versioned-sources-as-first-class-articles--wikipedia--laws-2026-07-10-maintainer-directed-mark-for-the-future-version--not-now)
> and the [2026-06-12 section](#wikipedia-as-a-first-class-living-source--the-law-model-maintainer-concept-2026-06-12-supersedes-the-earlier-stub);
> official statistics — the 2026-06-12 and 2026-06-25 sections; legacy single-file backup — the
> RESTORE and IMPORT removals. Each carries a cross-reference. **Merging them would risk exactly what
> protocol rule 5 forbids: the 2026-06-12 Wikipedia section carries the SUPERSEDING auto-track ruling,
> which must survive verbatim.** A duplicate pair is cheaper than a lost ruling.
>
> **Reality-check pass, 2026-09-16 (Q1141 = a, FULL depth; A4 = (b)).** All 51 sections were re-checked
> against the tree again, and **fourteen** now carry a dated `Reality check 2026-09-16` note. A4's other
> two clauses were found already satisfied and are recorded as such rather than redone: the four
> embedded ledgers are archived (above) and the three duplicate pairs are cross-linked and unmerged.
>
> **The finding worth putting at the top: the 2026-09-07 pass was itself wrong in places, and two of
> its banners were wrong the day they were written.** The Lunar-effects banner called the testing
> framework "designed-only" while `src/analytics/lunar.py` had carried the whole thing since
> 2026-07-03 — and a further pre-registration control shipped 2026-09-09, two days AFTER that banner.
> The Open-Meteo banner listed "signal-keywords" as remaining; they shipped 2026-07-03/07-08.
> Neither had aged: a re-check phrased in the DESIGN's own vocabulary cannot see an implementation
> that solved the problem another way, which is precisely the item whose blocker was interesting
> enough for someone to solve creatively. **Every wrong sentence is kept beside its correction**, here
> and in each section, because a status line that was wrong is itself the finding and deleting it hides
> that the re-check mechanism can fail.
>
> Method: six reader agents proposed findings; every correction was then re-verified by hand against
> the tree with the `file:line` that proves it, and the two figures in the de-US-centring section were
> settled by RUNNING `scripts/catalog_coverage_report.py` rather than by reading it.

## Versioned sources as first-class Articles — Wikipedia + laws (2026-07-10, maintainer-directed; MARK FOR THE FUTURE VERSION — not now)

> **Cross-reference (2026-09-07):** this is the NEWER of the two Wikipedia sections. Its 2026-06-12 predecessor, *"Wikipedia as a first-class LIVING source — the law model"*, is further down this file and is **not** superseded wholesale — it carries the superseding auto-track ruling (track a whole edition after a dump download, retiring per-article tracking) that this section builds on. Read both; merge neither.

**The directive (maintainer, verbatim intent).** Significantly revamp Wikipedia article
handling. Today it "seems that we're downloading entire language-based corpora" (dumps) and the
articles inside a corpus "don't seem to be available when searching for keywords." The maintainer
wants: **all Wikipedia articles from all of the app's UI-language editions automatically scraped
and added to the database, with all article metadata linking to the original article source — the
same way any other source-type's articles are scraped.** The *only* difference from a normal
article is that Wikipedia articles **change over time**, so the **track-change / audit / version
history should be linked to each article the same way a synthesis or a translation is linked to an
article, with its own metadata.** Wikipedia articles must go through the **keyword engine, date
extraction, When×Where×Who, sentiment — the full pipeline. They ARE articles and should be treated
as such.** **The same applies to country's laws**: a law is an Article (metadata, keywords, dates),
and — like a Wikipedia article — it needs version control / audit trail / track-change linked to
each law.

**The unifying principle:** a **VERSIONED SOURCE = an Article (the primary object, through the one
`index_article` hook) + a linked revision/audit layer keyed by `article_id`** — architecturally the
`ArticleAnalysis` pattern (`article_id` FK · `kind` · `result` · provenance), which is exactly how
LLM summaries/translations already attach to an article. Wikipedia and laws are the first two
instances of this one pattern; any other source that has an authoritative changing text (official
statistics vintages, tracked gazettes, case-law) can reuse it later.

**Current state (code-verified 2026-07-10 — so the record is honest):**
- **Wikipedia — partially there for WATCHED PAGES.** `src/wiki/corpus.py` already upserts a watched
  page as ONE corpus `Article` through the single `index_article` hook (keywords + When×Where×Who
  follow), under ONE catalog `Source` per edition (`Wikipedia (en)`, domain `en.wikipedia.org`, so
  wiki rows stay filterable), carrying `latest_text` + `latest_text_revid`. So watched-page wiki
  articles DO get keyworded and ARE searchable (the omnibar wiki-content search, shipped 2026-06-21).
  Per-revision full text is stored in `WikiRevision.full_text`.
- **The gap the maintainer hit:** downloaded **dumps are essentially files.** `ingest_dump_page` /
  `ingest_dump_pages` (corpus.py) can ingest a *given title list* from a downloaded dump through the
  same pipeline, and `dump_index.py` builds a title index — but there is **no automatic whole-edition
  ingest** and **no auto-track-after-download**, so downloading `enwiki` does NOT populate the corpus
  with all its articles as searchable, keyword-indexed Articles. This IS the standing "dumps → corpus
  ingestion path" + the recorded-but-unbuilt **superseding ruling** (2026-06-12): *once an edition
  dump is downloaded, the whole edition is tracked automatically; per-article watching is retired;
  dump = baseline, `recentchanges` = the delta.* This directive makes that ruling the plan of record.
- **Laws — a SEPARATE tracked vertical, NOT yet Articles.** `LawDocument` + `LawRevision` (baseline →
  diff → flag, `src/law/track.py`, explicitly "mirrors the Wikipedia tracker") track legal documents
  and their versions, but law text does **not** flow through `index_article` — so laws are **not**
  corpus Articles and do **not** go through the keyword engine / date extraction / metadata pipeline.
  The directive promotes `LawDocument` to a first-class Article, with `LawRevision` becoming (or
  feeding) the per-article linked audit layer — the same pattern as Wikipedia.

  > **Reality check 2026-09-16 (Q1141 = a, full depth):** **the bullet above is now FALSE, and is kept for the record.**
  > Law text DOES flow through `index_article`: `src/law/corpus.py:178`
  > (`upsert_law_corpus_article`, whose header says it "mirrors `src/wiki/corpus.py`
  > deliberately"), wired live from `src/law/track.py:156-158`, each jurisdiction given its
  > own `source_type="legal"` catalog Source. It landed 2026-07-14 — four days AFTER this
  > section's own directive date. The section's item 6 ("confirm laws routed through
  > `index_article` don't pollute…") therefore reads as pending while it is already true.

**Design points to settle when built:**
1. **Article-first, version-linked schema.** The Article row is canonical and carries `latest_text`;
   the revision history is a linked layer (`WikiRevision` / `LawRevision` generalized to an
   article-keyed audit trail, sibling to `ArticleAnalysis`). Metadata links to the original source
   (canonical URL + revid + edition `Source`), exactly like a scraped article's provenance.
2. **Bulk ingest = the DUMP, not per-article network scraping.** "Automatically scraped like any
   other source" is the *outcome* (all editions as first-class Articles); the honest *mechanism* at
   full-edition scale is **dump-as-baseline + `recentchanges`-delta**, because per-article HTTP
   scraping of ~6M+ enwiki articles would hammer the network and never finish. Ongoing changes arrive
   via `recentchanges` and re-run `index_article` (so keywords/dates follow the newest version, as
   watched pages already do).
3. **This is SCALE-CRITICAL and collides with the 0.2 mandate.** Ingesting all UI editions is tens of
   millions of articles — this is squarely the 5 TB / snappiness / storage-hygiene problem
   ([`docs/product/SCALE_ROADMAP.md`](product/SCALE_ROADMAP.md)). Tiered depth (which editions, article namespace only, size honesty per
   edition), the keyword-junk/segmentation rulings (zh/ja/th), and the persisted-columnar/rollup work
   are all prerequisites. Do NOT start this before the P0 scale set lands.
4. **Version layer honesty.** The audit trail is stored + shown with provenance (revid, timestamp,
   ORES/flag signals already exist for wiki); never a fabricated "importance" of an edit — surface the
   measured delta, as the current trackers do.
5. **Dedup + metadata parity.** Wiki/law Articles dedup by content hash like any article; the edition
   `Source` + `recentchanges` provenance stays a filterable class (email-vs-web-vs-wiki-vs-law
   separable), so the corpus never silently blends a Wikipedia claim with a reported one.
6. **Build-time checks:** confirm the whole-edition ingest is idempotent per (wiki, title, revid);
   confirm laws routed through `index_article` don't pollute source-competitive/trust views (a law is
   a primary document, not a news source — it may want its own `source_type`); reconcile with the
   backup stance (`wiki_dumps/` is excluded as re-downloadable, but the *ingested Articles* ride the
   corpus backup — decide whether re-ingest-from-dump or backup-the-rows is the restore path at scale).

**Status: recorded, NOT built. Future version, gated on the P0 scale set.** Tracked on the roadmap
under "Wikipedia as a living source" and the world-law vertical.

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **HALF-SHIPPED — say which half.** The LAWS half shipped
> 2026-07-14 (above). The WIKIPEDIA whole-edition half is genuinely unbuilt and correctly
> described: `src/wiki/corpus.py:449` `ingest_dump_pages()` is bounded (`limit: int = 1000`)
> and operator-chosen, and `fetch_recentchanges` (`src/wiki/client.py:81`) still has no
> consumer. One blanket "NOT built" over two verticals is how the shipped one stays invisible.

### The Settings surface says the opposite (2026-07-31, maintainer, Settings-tab review)

Reviewing every Settings subtab, the maintainer landed on the same principle from the UI side and
ruled the **Wikipedia subtab a future revamp — explicitly NOT touched by the 2026-07-31 Settings
restructure**, recorded here rather than built:

> "Wikipedia should be considered as a source like any other journal, the only difference being that
> we should track changes with an audit trail. So currently the interface suggests that wikipedia
> articles are not part of the corpus and deserve a separate search tool and so forth. We should
> address that."

This is the design above stated as a UX defect, and it is worth keeping distinct from it because it
is **actionable earlier and independently of the scale-gated ingest**. `#set-wikipedia` presents
Wikipedia as a parallel universe with its own machinery — *Wikipedia change-tracking*, *Watch a
page*, *Flagged changes*, *Wikipedia offline baselines*, and its own *Search downloaded dumps (full
text)* box. The framing teaches the user that wiki content sits outside the corpus and needs its own
search, which is **already false for watched pages**: they are real `Article` rows under a
per-edition `Source`, keyworded through `index_article`, and reachable from the omnibar. The subtab's
shape contradicts what the code already does.

Two consequences to settle when the revamp is scheduled:

1. **Separate the acquisition plumbing from the reading surface.** Dump downloads and watchlists are
   acquisition — they belong wherever other source acquisition lives (invariant #8: data tabs show
   DATA, Settings holds plumbing). What must NOT persist is a *second search tool*: one corpus, one
   search. Retiring `Search downloaded dumps (full text)` is gated on the omnibar genuinely covering
   dump content, which is the unbuilt whole-edition ingest above — so the honest interim is to state
   plainly *why* a separate box exists (dumps are files, not yet ingested), not to hide it.
2. **The audit trail is the only thing that should look different.** Under the versioned-source
   pattern, "tracked changes" is a per-article linked layer, so its natural home is the article
   reader (a revisions view), not a Settings panel listing *Flagged changes* corpus-wide.

Until then the subtab stays as-is by ruling; do not partially restructure it, because a half-move
would leave the misleading framing while breaking the machinery that currently works.

## Remove the legacy single-file backup RESTORE (2026-07-01, maintainer-flagged)

> **Cross-reference (2026-09-07):** pairs with *"Legacy single-file import — scheduled for REMOVAL"* (2026-07-29) further down — the RESTORE half and the IMPORT half of one retirement. Verified 2026-09-07: single-file CREATE is already retired; `POST /legacy/restore` and the 2 GiB upload cap survive by design until the format is fully gone.
>
> **RULED 2026-09-15 — THE RESTORE HALF IS KEPT FOREVER (Q215 ⛔ = a), so the section below
> is a RECORD of a 2026-07-01 flag, not a pending task.** The answer sheet settled it as the
> docstring already committed: every legacy backup an operator holds must stay restorable,
> which is also what `ACCEPTED_BACKUP_SCHEMAS` now makes structural (`S04-04`, 2026-09-16 —
> a format bump that only ever ADDS to that set). Nothing in the list below was done, and
> nothing in it should be done on the strength of this file alone.
>
> **The conflict is LISTED, not resolved (protocol rule (6)).** Register entry `C1` reads
> «a, but wait for version 0.7» — a removal authorised for 0.7 — against Q215's keep-forever.
> `RC02` ⛔ went out to ask and came back BLANK, so it stays PENDING and is never defaulted.
> Until it is answered, Q215 = a governs and no 0.7 removal row exists.

The size-capped single-file backup **create** was retired 2026-07-01 (the `POST
/api/backup/v2` endpoint + the `v2Backup` UI are gone; backups are made by the unified
volume/folder export). The **restore** of an existing single-file backup was KEPT as the
migration path (additive merge). The maintainer asked to **remove that restore too in a
future release**, once the single-file format is fully retired. When doing so:
- remove `read_artifact` + `write_backup_v2` from `src/backup/artifact.py` (the latter is
  only kept now as the internal artifact-builder the restore/torture tests use — it goes
  WITH the restore), the `/api/backup/v2/restore/{preview,commit}` endpoints +
  `_stage_upload` + `_MAX_RESTORE_BYTES`, and the `#backup-panel` "Restore a legacy backup
  file" UI (`v2Preview`/`v2Apply`/`v2Discard`);
- the additive-merge engine (`src/backup/merge.py`) STAYS — the volume/folder restores use
  it. Keep the torture acceptance suite building its artifacts another way (or retire the
  single-file cases). The unified Import (folder discovery) already detects a legacy
  single-file backup and can point at this restore until it's removed.

> Forward-looking ideas that are **not** committed work yet — a place to elaborate a
> direction before it earns a `ROADMAP.md` slot. Nothing here is promised. Each idea is
> held to the same bar as shipped work: **honest by construction** (real, provenanced
> data with as-of dates; predictions clearly labelled as such), **local-first / offline**,
> and **the user disposes** (we surface, never fabricate or decide).
>
> **Revised 2026-06-11 (maintainer-ordered reality check):** everything verified
> against the code; shipped material was REMOVED rather than carried as stale
> STATUS notes (git history and `docs/CHANGES.md` keep the record). Two earlier
> claims were corrected in the process: the ten-scenario-cards section said
> "SHIPPED" when only 3 of 10 cards became recipes, and the two-hop keyword
> graph stub said "future" when the layered graph had in fact shipped.
> Shipped-and-gone from this file: events agenda core + feeds A/B design +
> event-family dedup; personality/easter eggs; keyword super-groups; offline
> vector map (bundled coastline + gazetteer pins); two-hop layered graph;
> LLM catalog decisions; diagnostics keyword log slice 1; temporal map layers
> 1–2; hazards relay; offline discovery channels (RM-19 slice); evidence-tier
> slice 1; trans-language groundwork (signatures + curated rings); the v0.0.7
> session-handoff notes (dead).

---

## FIELD-TEST REMARKS 2026-06-24 (maintainer; PARKED — the diagnostics fix comes first) — ARCHIVED

> Moved verbatim on 2026-09-07 to
> [`docs/archive/future-developments/FIELD_TEST_REMARKS_2026-06-24.md`](archive/future-developments/FIELD_TEST_REMARKS_2026-06-24.md) — it was an
> embedded historical ledger, not design intent. Nothing was dropped. Its still-open items are
> tracked on the live boards (`CLAUDE.md` Open queue · `docs/ROADMAP.md`).

## CONSOLIDATED TO-DO (rechecked & complete, captured 2026-06-24) — ARCHIVED

> Moved verbatim on 2026-09-07 to
> [`docs/archive/future-developments/CONSOLIDATED_TODO_2026-06-24.md`](archive/future-developments/CONSOLIDATED_TODO_2026-06-24.md) — it was an
> embedded historical ledger, not design intent. Nothing was dropped. Its still-open items are
> tracked on the live boards (`CLAUDE.md` Open queue · `docs/ROADMAP.md`).

## The 0.0.9 sequencing (maintainer-agreed 2026-06-11) — ARCHIVED

> Moved verbatim on 2026-09-07 to
> [`docs/archive/future-developments/SEQUENCING_0.0.9_2026-06-11.md`](archive/future-developments/SEQUENCING_0.0.9_2026-06-11.md) — it was an
> embedded historical ledger, not design intent. Nothing was dropped. Its still-open items are
> tracked on the live boards (`CLAUDE.md` Open queue · `docs/ROADMAP.md`).

## DATABASE RELIABILITY MANDATE — backup/restore as an OS-grade tool (maintainer-ruled 2026-06-11)

> **The ruling (verbatim intent):** before any personal data is scraped
> (newsletters), the database tooling must be *absolutely reliable* — "it's like
> the backup/restore function of an OS. If it's not entirely reliable, it should
> not exist, and I'd like it to exist."

**Requirements (maintainer-stated):**
- **Everything included.** A backup must carry the WHOLE app state — articles,
  keywords + mentions + families/super-groups/overrides, Wikipedia snapshots and
  tracked pages, newsletters, financial/commodity/index series, law documents and
  revisions, events/subscriptions, custody log, annotations, settings. Today's
  backup is the SQLite file snapshot (which does hold all tables) — but **import/
  merge, dedup and verification do not cover every domain**, and side files
  (keys, configs/overrides, data/*.jsonl logs) live outside it. The gap analysis
  is the first deliverable.
  - **Backups MUST include the downloaded Wikipedia dumps (ruled 2026-06-13,
    maintainer — REVERSES design D3).** The offline Wikipedia downloads in
    `data_dir()/wiki_dumps/` are today DELIBERATELY EXCLUDED from oo-backup-2
    (D3 "re-downloadable", listed in `_excluded_inventory()`,
    `src/backup/artifact.py`). That is now overruled: a restoring user must NOT
    have to re-download an entire Wikipedia library (multi-GB to tens of GB,
    brutal over Tor). MARKED FOR FUTURE DEVELOPMENTS — not implemented this
    session, per the maintainer's "implement now or mark it". Open design
    decisions when built: (a) **dedup by checksum** across backups so an
    unchanged dump is never re-stored, and decide whether dumps ride the MAIN
    artifact or a **separate companion artifact** so a user can still take a
    small/quick state-only backup honestly (the manifest stating which it is);
    (b) the **additive-restore merge must place FILE members** into `wiki_dumps`
    (the merge engine today merges DB tables, not on-disk files) — bit-identical
    dedup, never overwrite a differing local dump; (c) the **encrypted-artifact
    key rule still holds** (members protected by the artifact's OOENC1 envelope);
    (d) the manifest keeps listing what IS and ISN'T carried. Cross-refs: the
    superseding "edition-wide auto-track after a dump download" ruling (a dump is
    becoming the corpus BASELINE, which strengthens the case to preserve it) and
    the additive-only restore ruling.
- **Import with duplicate handling that cannot corrupt.** Merge-import (never
  replace), bit-level duplicate detection (content hash + byte comparison), FK
  remapping, a dry-run preview before commit, and a post-merge integrity
  verification pass (counts + hash spot-checks + FTS rebuild check). A failed or
  interrupted import must leave the original database untouched (work on a copy,
  swap atomically).
- **Export both encrypted and plaintext**, the encrypted flow being the default
  (passphrase → download); restore accepts both, says which it got, and verifies
  before touching anything. Each article keeps its content hash + an
  authentication hash (tamper evidence across the export boundary).
- **Provenance safeguards** (from the earlier backup-merge stub, now folded in):
  merged rows keep their origin and are never laundered into first-party
  evidence; incoming custody signatures are *verified*, not trusted.
- **LOCAL at-rest encryption by default (maintainer-refined 2026-06-11 — "not
  just on export, locally"; UI SIMPLIFIED by ruling same day):** the working
  database FILE on disk is SQLCipher-encrypted; a copied or seized `*.db`
  without the key is random bytes. **The start-up UX (maintainer-specced):**
  when the app starts it asks for THE passphrase — one stable secret, "like a
  user ID", same every time — and unlocks the storage. At FIRST launch, a
  plain note: choose something unique and remember it; **there is no recovery
  and no decryption alternative.** Maintainer's recorded rationale for
  no-recovery: the database can be reconstituted from the web's corpus — it
  holds no personal information beyond what was scraped and algorithmically
  deduced from public sources, so a lost passphrase costs re-collection time,
  not unique data. (The earlier recovery-key rider is superseded by this
  ruling.) `OO_DB_PASSPHRASE` env for scripted/headless runs.
  **Recorded contingency:** this premise EXPIRES when the newsletter domain
  ships — mailbox content is personal and NOT reconstitutable — so the
  no-recovery choice must be consciously revisited before newsletters land
  (options then: optional recovery key, or a re-key/export checkpoint).
  **Honesty constraint on sequencing:** the passphrase prompt ships TOGETHER
  WITH the encryption, never before it — a lock screen over a plaintext file
  would be fabricated security, the exact thing this project forbids.
  **Layering note (maintainer question 2026-06-11, answered):** DB-level
  encryption is NOT redundant under full-disk encryption — the two cover
  different machine states. FDE protects only the powered-OFF disk; once
  booted/unlocked it is transparent to every process. The encrypted DB file
  stays ciphertext in exactly the states FDE doesn't cover: a machine stolen
  while running/suspended, an unlocked machine inspected, malware or sync
  copying files off a live system. The layers are independent only if their
  passphrases differ (same secret = one layer); and NO at-rest layer protects
  a compromised running session (keys live in RAM) — stated wherever shown.
  Existing databases: a one-way encrypt tool, snapshot first, explicit consent
  — never a silent conversion on upgrade. Portability checkpoint: sqlcipher3
  wheels verified on Linux+Windows+macOS before committing to the driver.

**Sequencing (standing rulings combined):** design TOGETHER with SQLCipher
at-rest encryption (ruled GO, own fresh session — one coherent key story), and
**the newsletter scraper waits until this is done.**

---

## Newsletter scraper — email/newsletter intelligence (gated on the mandate above)

**The goal (maintainer-stated 2026-06-11):** ingest the operator's newsletters
as a first-class corpus domain. A detailed implementation plan already exists in
`docs/ROADMAP.md` ("Email & Newsletter Intelligence"); `scripts/import_eml.py`
is the manual seed of the path.

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **both artifacts this sentence names are wrong, and the feature
> is far past "a manual seed".** (a) `scripts/import_eml.py` was DELETED on 2026-06-16
> (commit `5ccc01e2`) because it captured To/Cc/Bcc recipient identity — an
> anonymize-at-ingest violation — five days after this section was written; the
> 2026-09-07 pass over this file did not catch it. (b) `docs/ROADMAP.md` carries no
> "Email & Newsletter Intelligence" heading; the plan is
> `docs/product/EMAIL_NEWSLETTER_IMPORT_PLAN.md`. (c) A full live-mailbox pipeline is
> SHIPPED: `POST /api/newsletters/mailbox` (`src/api/ingestion.py:590`) over IMAP/POP3,
> a registered background job, a Settings UI (`src/static/index.html:1902`), and it never
> stores credentials. What is genuinely open here is the publisher ATTACH (Q1151) — the
> resolver exists and is pure (`src/ingest/newsletter_source.py`), the write path does not
> use it.
 What makes this different from web sources — and
why it is **deliberately blocked behind the database mandate** — is that it is
**personal data**: a mailbox identifies the operator, their subscriptions and
their reading life. The bar:
- **Local-only, operator's own mailbox, explicit opt-in** — fetched via the
  operator's credentials (IMAP/.eml import), never a hosted relay; credentials
  stored like the custody keys, never in plaintext config.
- **Newsletters ride the same substrate**: provenance (sender, list-id, fetch
  time, content hash), dedup, keywords/mentions, the reader, and — critically —
  **backups and merge-import carry them with full fidelity** (the mandate's
  "everything" clause is what unblocks this).
- **Privacy asymmetry stated in the UI**: newsletter content may embed tracking
  pixels/links — strip/neutralise them at ingest (no remote-image fetches), and
  say so honestly.
- At-rest encryption (SQLCipher batch) matters MORE here than anywhere; another
  reason the sequencing is what it is.

---

## When × Where × Who anchoring — persist the extractors at ingest (maintainer question 2026-06-11; CONFIRMED GO in field report #2 same day — at scrape for every article incl. wiki, + backfill; sequenced after the DB batch)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** Persisted at ingest through the one `index_article` hook — `article_mentioned_places` and `article_entities` are real tables in `src/database/models.py`, dates via `src/timemap/datestore.py`. Deduced stays labelled deduced. Read below for the design rationale, not for status.

**Honest state today (code-verified):** every keyword mention is anchored to an
article + a time (`observed_on`) + the SOURCE's place (country/city — coverage
origin, corrected by the 0.09 migration). The When/Where/Who extractors
(`src/timemap/dateextract|locextract|entextract`) exist and are honest — but
they run **at read time, per article, in the reader view only**; their output is
not persisted, so nothing anchors extracted event-dates, event-places, people or
organisations to keywords or to the map/analytics layers.

**The development:** run the three extractors **at ingest** (and via a backfill
pass), persist their output with snippet provenance + rule notes (the existing
"deduced, never confirmed" discipline), and anchor them:
- per **article**: stored event-dates/places/entities (the reader stops
  recomputing; the corpus becomes queryable by them);
- per **keyword mention**: optional event-place (distinct from coverage origin)
  feeding the temporal map's mention layer (the standing "NEXT" item);
- per **entity**: a corpus-wide people/organisations layer (counts, languages,
  co-occurrence with keywords) — the WHO axis the convergence engine needs.

Cost honesty: extraction is lexical and bounded, so ingest overhead is small;
backfill is a one-time scheduled job with progress. Every stored deduction keeps
its method note and is displayed as deduced — never promoted to fact.

---

## Space–time layers 3+4 — convergence detection + the watch-rule engine (the 0.0.9 flagship)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/analytics/convergence.py` (independence measured by DISTINCT SOURCES, the shared-origin flag, the non-causation caveat) and `src/analytics/watches.py` + the `watch_matches` producer, on by default per the 2026-06-17 ruling.

> Layers 1–2 (the unified Signal lens over map + timeline) shipped in 0.07.
> What remains is the payoff. Strengthened since the original design by the new
> WHO axis (above) and the corrected mention geography.

### Layer 3 — synchronicity / convergence detection (honest, not oracular)
Scan for **space-time cells (region × window) where several *independent* domains
light up at once** — an upcoming agenda event **+** a keyword spike **+** a market
move **+** a law change. Reported as real co-occurrence (counts, dates, the
actual signals, sample sizes) — **never** causation or prediction, and the
correlation ≠ causation line is printed with it.

### Layer 4 — "if-this-then-WATCH" rules (forecasting-adjacent, so hard guardrails)
A user-defined, fully transparent rule engine — an *attention director*, not an
oracle. A rule is a conjunction over **real stored signals**; a match surfaces
**exactly which conditions hold** (explainable, auditable). The "then" is the
user's labelled hypothesis, presented as a prompt to investigate. Rules are
user-owned, editable, reversible; example rules ship **off by default**; no
black-box scoring (the quarantined credibility analyzer remains the cautionary
tale). **RESOLVED 2026-06-16 (fork-2) — NOW ACTIVE: build the FULL "Watches view +
history" UX.** A saved watch (a conjunction over real stored signals) is evaluated
LOCALLY by the existing background analytics pass and surfaces a Lead card on a match;
PLUS a dedicated Watches panel — saved watches · match history · per-watch
enable/edit/delete. Off by default, local-only, NO notifications / network / telemetry.
The convergence frontend VIEW + the shipped `GET /api/insights/convergences` endpoint
(#231) are its substrate.

### New Home producers once 3+4 exist
"Converging now" · "On the horizon" (agenda ∩ tracked keywords) · "Through
time / anniversary lens" · "Your watch-rules fired" — each listing the real
contributing signals.

**Build sequence:** (1) convergence scan over the existing Signal model;
(2) the two read-only producers; (3) the rule engine + "rules fired";
(4) the alert tiers below.

---

## Hazard & news alerting layer (parked from the climate/weather vertical)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED, and superseded in shape by the 2026-07-24 ruling A9** — hazards are INGESTED AS ARTICLES with a distinct HAZARD provenance class, not held as an ephemeral snapshot: `src/hazards/parse.py` + `src/analytics/alerts.py` + the compact Home strip and the map rings.

The hazards relay (GDACS/USGS, map layer) shipped in 0.07. Still future: the
**local, severity-tiered alert layer** — triggers from high-severity hazard
entries, tag-families firing in fresh news (`nuclear`/`outbreak`/`coup`…),
watch-rule matches and convergence cells. Tiers info · watch · urgent; urgent
surfaces as a Home banner. Guardrails unchanged and non-negotiable: **local
only** (no external push, ever), explainable (every alert cites its real
triggering signals), user-owned thresholds, severity from the *source's* scoring,
and the honest coverage line: "a source we watch reported this", never "this is
everything happening". Also still future from that vertical: official
short-horizon forecast relay (Open-Meteo/NWS, with issuer + issue-time +
horizon), and ReliefWeb/FEWS NET/WHO humanitarian channels.

---

## Events agenda — the open remainder

The agenda core shipped (catalog, subscriptions, facets, event-family dedup,
verified feed directory). Still genuinely future, all queued in CLAUDE.md:
- **Calendar VIEWS**: list / week / month / trimester / semester / year / decade
  switcher (the tab has only the list).
  > **Reality check 2026-09-16 (Q1141 = a, full depth):** SHIPPED — all seven views exist
  > (`src/static/index.html:990`, `<nav id="agenda-views">` with seven `data-tab`
  > buttons; `src/static/app-agenda.js:150` drives them through `ooSubtabs`), and the
  > month GRID the field report asked for is the DEFAULT (`app-agenda.js:949`).
  > "the tab has only the list" is kept above as the claim that was wrong.
 **Field report #2 (2026-06-11): the
  DEFAULT becomes a month GRID — 4–5 week rows, brief event descriptions,
  like a regular agenda — with customizable view options.**
- **Month-spanning events** ("Dry January"): a duration/whole-month kind in the
  schema, rendered as a banner across the month, not a single-day pin.
- **Catalog depth** ("we should be flooded; it's the point of datamining"):
  elections worldwide, summits, central banks, parliaments, courts, UN
  observances, fiscal dates… every entry sourced, movable dates marked,
  subscribe-default stays off-flood.
- **Full iCal import into the agenda** (feeds → exact dated events, idempotent
  per (source, uid)) — the verified directory covers discovery; import is the
  missing half.
  > **Reality check 2026-09-16 (Q1141 = a, full depth):** SHIPPED, and automatic — `src/events/feeds.py:659`
  > `auto_import_due_feeds` ("ruled 2026-06-15 'auto-import everything'", round-robin by
  > least-recently-imported so every feed is eventually covered), called each collect pass
  > from `src/scheduler/runner.py:1311`. Idempotency is keyed on `(title, date)` plus uid
  > unioning rather than literally `(source, uid)`: the property holds, the key differs.

- **Saved-filter "smart calendars"**: subscribing to a *tag query* ("all
  elections in Africa") as the natural subscription unit.
- **Agenda tab translation** (currently the worst i18n surface).

### Recurrence + world calendars + the astronomy layer (field report #2, 2026-06-11)

The maintainer saw "Independence Day (Mexico) 2026" as a one-off — root
cause verified: the bundled `world_events.yml` is already recurrence-based
(`cadence: annual, month, day`) and simply has no Mexico entry;
>
> **Reality check 2026-09-16 (Q1141 = a, full depth):** the Mexico entry now exists — `configs/world_events.yml:71`,
> `cadence: annual, month: 9, day: 16`. The root-cause ANALYSIS stands; its example is closed.
> **imported
ICS feeds store year-pinned instances**, which is where single-dated
"recurring" events come from. The design that unifies it all:

- **One recurrence model**: an event is a RULE (annual fixed-date; movable
  with method; span) plus optional dated INSTANCES (from feeds), plus an
  optional `since:` origin year (Mexico: 1810 — render "since 1810", and the
  temporal map can show it on every year it existed, not one pin).
- **Worldwide preloads, honestly**: bank holidays via the existing verified
  feed directory + a bundled computed set; **Islamic (moon-based) dates
  computed from the tabular calendar and labelled "computed — actual
  observance may differ by ±1 day (moon sighting)"**; Hindu/Buddhist major
  observances from *published, sourced date tables* (movable-marked) — we do
  NOT fabricate a panchanga engine; regional variation is stated. The
  current catalog's Christian-centring is a coverage bug, treated like the
  source catalog's US-centring: measured, then balanced.
- **The astronomy layer — a reliable LOCAL mathematical model**: full moons
  (and phases) computed with the standard Meeus algorithms (accuracy
  ~minutes; unit-tested against published almanac values, the same pattern
  as the model-catalog freshness test); solar/lunar **eclipses from a
  bundled public canon table** (provenance + license recorded) rather than a
  half-right computation — type, magnitude and "visibility is
  location-dependent; not computed for your location" stated per event.
  Every astronomical entry carries `method` + `accuracy`. Zero network at
  boot: all of it bundles as data; nothing auto-fetches.
- Speeds on the temporal map player extend to **0.05×–16×**, log-stepped
  (the maintainer's calibration: today's 0.1 is about the useful 1×).

---

## Network switch — layered guarantees, stated honestly (field report #2, 2026-06-11)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **PARTLY SHIPPED.** The airplane-mode socket-level guarantee is real and is a non-negotiable (`src/ingest/airplane.py`), with the ONE consent popup (invariant #14). What remains design-only is the OPT-IN privileged OS layer (`oo-netcut`) — no such module exists.

The maintainer asked for airplane-mode clarity and "physical kill-switch"
reliability, including no *inbound* packets, "linked to the hardware driver
like a webcam light". The honest layering this becomes:

1. **In-app (what the button truly controls today):** the kill switch gates
   the single fetch path; airtight is achievable and testable — every
   outbound socket must route through one guarded factory, with a test that
   fails the build if any module opens its own. Inbound: the app binds
   loopback only and, when offline, holds no outbound sockets — there is
   nothing addressed to it to receive. The button copy says exactly this
   scope.
2. **UI semantics (ruled):** airplane-mode pattern — one constant
   icon+label whose FILL is the state (filled = offline engaged); never an
   action glyph as a state label. State repaints immediately on every
   transition including implicit ones (a collect run clears the kill switch
   server-side — api/scheduler.py:73-75 — and the UI must not wait for the
   5s poll). **Every transition to online first shows ONE consent popup**:
   what is about to happen, which hosts/categories will be contacted, and
   the machine's LOCAL interface IPs. We never fetch a public-IP echo
   before consent — that would itself be a network call while "offline";
   the popup says the public IP is whatever the ISP/VPN exposes.
3. **OS layer (opt-in, privileged, never silent) — INTERFACE-AGNOSTIC
   (maintainer correction 2026-06-11):** we hold no dom0/hypervisor
   privileges from inside an AppVM/DispVM — NetVM-detach is not ours to
   perform, and Qubes must not be special-cased. The cut operates on the
   interfaces the app's OWN environment exposes — the same enumeration the
   consent popup lists as local IPs — and works identically whatever
   stands behind them (a NetVM's virtual NIC, a direct router, a VPN
   tunnel):
   - **firewall drop-all** (nftables/iptables table added/removed by the
     helper): blocks **both directions, inbound included** — the precise
     answer to "we shouldn't receive packets either" — and re-enables
     cleanly without link flapping;
   - **`ip link set <iface> down`** for every non-loopback interface
     (takes VPN tun devices down with the rest);
   - `rfkill` demoted to a bare-metal *radio* bonus (virtual NICs have no
     radios);
   - Windows (`netsh interface set interface … disable` /
     `Disable-NetAdapter`) and macOS (`networksetup` / `ifconfig down`)
     equivalents behind the **one helper** (`oo-netcut`), per the
     universal-portability mandate.
   Elevation is explicit and narrowly scoped: a single operator-installed
   sudoers line for the helper, documented, never silent; where elevation
   is unavailable the button honestly shows app-level scope only.
4. **Honest limits, always stated:** we control the interfaces OUR
   environment exposes; whatever sits beneath (host OS, NetVM, router,
   VPN server) may remain online — the button names the layer it
   controls. A userspace app can never equal a hardware-wired webcam
   light, because software below it can be compromised; we say so
   wherever the switch is explained (same threat-model honesty as the
   at-rest encryption).

---

## Reliable Tor & per-source transport (maintainer concept + question 2026-06-13)

**The concept:** integrate a reliable, up-to-date Tor connection into the app
via an open-source library, enabling *per-source transport* — clearnet for
sources that block Tor, Tor for the rest — "to protect the user ID from other
sources." My honest, critical, scientific assessment (recorded for memory):

**1. The library landscape (honest maturity).** There is **no pure-Python
Tor** — Tor is C (or Rust via Arti). Python libraries *control* a Tor process,
they don't embed the network logic:
- **Stem** — the **official** Tor Project controller library (LGPLv3). Mature,
  reliable; can launch/manage a `tor` subprocess and read its bootstrap state.
  You still need a `tor` binary (user-installed, or bundled ~few MB like Tor
  Browser does). This is the pragmatic, reliable path **today**.
- **txtorcon** — Twisted/async Tor controller; same "controls a process" model.
- **Arti** — the Tor Project's **Rust rewrite**, an *embeddable* client crate
  (`arti-client`). This is the long-term answer to "embed Tor as a library."
  **But** as of the Jan-2026 knowledge cutoff its **Python bindings are
  nascent** and not a widely-used, battle-tested dependency — *verify current
  maturity before betting on it* (do not assert it's production-ready).
- **PySocks** (already a dependency) is only the SOCKS5 *client* — it talks to
  a Tor proxy, it is not Tor.

**2. The current model is the correct ethical baseline.** Today the user runs
and *trusts* a SOCKS proxy (e.g. Tor at `127.0.0.1:9050`); the app *uses* and
*verifies* it but **never claims to provide anonymity**. Embedding/managing Tor
would only **lower the setup barrier** (a real UX win) — it would NOT change the
guarantees, which still depend on Tor's properties + the user's opsec.

**3. The hybrid intuition — partly right, with caveats that forbid fabricated
security.** Per-source compartmentalisation is real: a clearnet source sees the
user; a Tor source does not. BUT clearnet for source A reveals, irreducibly:
the user's **real IP**, that they **run this specific app** (our honest bot UA
fingerprints it), and **their topic interest** — to A, to A's CDN/trackers, and
to the **ISP/network observer**. Cross-transport behaviour can also be
**correlated/linked**. So "protect the user from other sources" is only true for
the *Tor* sources; the *clearnet* sources fully identify the user. This is
exactly why **"never silently downgrade transport"** is a non-negotiable:
clearnet-for-some must be **explicit, per-source, consented, last-resort**, with
the UI **brutally honest** about what each choice exposes — never automatic,
never the default, never the headline feature.

**4. The superior alternative for "protect from other sources":** per-source
**Tor stream/circuit isolation** (`IsolateSOCKSAuth` — already our primitive,
used for parallel dumps) gives each source its own circuit, compartmentalising
*without any clearnet exposure*. Prefer this; it achieves the user's protective
intent without the deanonymisation cost.

**Direction (proposed, not yet scheduled):** (a) make Tor *easier* — an optional
in-app Tor setup (Stem-controlled `tor` process, à la the planned Ollama
installer), bootstrap progress shown, still "we use+verify, never guarantee";
(b) per-source circuit isolation **by default** when on Tor;

> **Reality check 2026-09-16 (Q1141 = a, full depth):** (b) is ALREADY ON — per-HOST Tor stream isolation is the
> default (`src/ingest/__init__.py:618-624`; `OO_TOR_STREAM_ISOLATION=0` disables it).
> It is listed here as "proposed, not yet scheduled"; it shipped. (a), (c) and (d)'s
> scraping-path half are still open — no `stem` import exists anywhere in the tree.

 (c) clearnet for
Tor-hostile sources only as an **explicit, per-source, consented opt-in** with
the full exposure stated; (d) keep the transport-aware verdict taxonomy (T4) so
a Tor block is surfaced honestly rather than auto-evaded. **Open questions:**
bundle `tor` vs require it vs wait for Arti's Python bindings to mature; whether
the honest bot UA should differ on a user-consented clearnet fetch; how to
visualise per-source transport state without implying anonymity we can't give.

---

## Continuous collection & fair ordering (field report #2, 2026-06-11)

"The intent of this app is to scrap everything. Scraping should never stop"
— background auto-collect becomes the default **after an explicit first-run
approval** (one consent design with the network popup above; zero-network
boot is untouched — nothing moves before the operator says go).

- **Ordering (maintainer's question, answer adopted):** per-country
  round-robin, ONE source per country then repeat — country order shuffled
  each cycle (no alphabetical bias), least-recently-scraped source chosen
  within a country, per-host politeness delays untouched (rotation also
  spreads load across hosts — good citizenship). This breaks the US-volume
  bias structurally: equal turns per country, not per source count.
- **Explainable schedule:** the activity panel / task manager shows which
  country is next and why ("round-robin cycle 14, 37 of 92 countries
  served, next: ke — least-recently-scraped: nation.africa").
- **Onboarding picker (BOTH, not either):** a first-run step where the
  operator picks countries/languages to emphasise (weights, not
  exclusions — excluded regions are a coverage hole, stated as such in the
  Library's regional-balance panel). Feeds the same scheduler.
- Builds on the de-US-centred catalog (ISO-2 canonical countries) and lands
  together with the download-manager/task-manager arbitration so a
  continuous background pass and user-clicked jobs negotiate visibly.

---

## Seven remaining space-time scenario cards (3 of 10 shipped)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **MOSTLY SHIPPED.** `src/briefing/producers.py` now carries ~45 producer functions; the manipulation half is listed in that section's own re-check below. Treat the count in the heading as historical.

Shipped as recipes: **Promises-due** (card 2), **Edit-war seismograph** (card 8),
**Region gone quiet** (card 4's corpus-blind-spot core). Still future — each a
candidate recipe over the existing substrate, same bar (signals with provenance,
never verdicts):
1. **"The warnings existed"** — rewind the timeline at a hazard's location.
3. **Disputed chronology detector** — where outlets' date/place assertions
   disagree, surfaced as claims side by side.
4b. **News-desert atlas** (the map view of card 4; the producer shipped).

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **three of the eight items in this list have shipped as
> registered producers** and are kept above for the record: card 3 `disputed_chronology`
> (`src/briefing/producers.py:2675`), card 7 `story_propagation` (`:2740`) and card 9
> `supply_chain_ripple` (`:2802`), each with a `src/briefing/catalog.py` entry. Cards 1,
> 4b, 5, 6 and 10 are genuinely absent — and for 5 and 6 the code says why itself
> (`src/briefing/recipes.py:17-19`: both are parked until their data is modelled).

5. **Silent disasters** — hazard severity vs zero local coverage in the cell.
6. **Law-takes-effect watch** — effective-date → coverage window in that
   jurisdiction.
7. **Story-propagation tracer** — where each subsequent report appears over
   time; a press-freedom lens.
9. **Supply-chain ripple view** — commodity move + chain-located coverage.
10. **Election-window integrity desk** — region-hour record of *reported*
    irregularities, exportable.

Plus the standing queue item: a dedicated /investigate view per card TYPE so
every Home card is clickable into a dashboard.

---

## Article corpora — the flagship analysis object (maintainer-ruled 2026-06-11)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED** as the `#an` analysis window with its subtabs; the two-parallel-windows debt this section predates was consolidated (see `CLAUDE.md`'s UI-rethink item 4).

The reader rework and the corpora system are ONE design (ledger entries
2026-06-11): the dedicated article window gains tabs — **Mindmap · Related
articles · Source description · Keyword analysis · Sentiment analysis** (the
two-class metadata header already shipped). Then: select several articles
anywhere in the app → "create a corpus" → its own window with the SAME tabs
computed over all members, PLUS the corpus-only tab: **source competitive
analysis** — how each source approaches a concept (angle, framing, sentiment,
volume, timing) with real visual representations; single articles never get
that tab (n=1 has no competition). Tag-driven corpora (multi-tag AND-selection
in Sources → "make this a corpus") and hand-selection are two entries to the
same object. Honesty: every per-source figure carries method + caveat + n; no
composite "source quality" number ever (CardSchemaError discipline extends to
corpus views).

---

## Clickable in-article keywords → the keyword analysis window, with a stats hover (maintainer concept 2026-07-01; DESIGN-ONLY)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED, both slices.** Slice 1 (2026-07-02): `src/static/reader.js:markArticleBody` marks the article's REAL indexed terms and opens `?analyze=<term>&tab=keywords`. Slice 2, the stats hover, shipped later as the `keyword-stats` endpoint + the `#oo-tip` hovers (counts only, no score).

**Concept (maintainer):** inside an article the user should SEE its keywords and be
able to CLICK them; a click opens the unified analysis window on the **Keyword** tab,
seeded with that keyword (a new window / browser tab). A "hover-like" affordance
comes later and shows keyword STATS — exact contents undecided ("I'm not sure what it
should show yet, ideally keyword stats"). **Build the basics first** (clickable →
analysis), design the hover after.

**Grounded in the existing architecture (verified 2026-07-01 — no new plumbing needed
for the basics):**
- The offline **reader** (`/api/articles/{id}/view`, a standalone server page +
  `reader.js`/`reader.css`, English-only per fork-1) already fetches the article's
  indexed keywords for its **Keywords tab**
  (`GET /api/insights/corpus-keywords?article_ids=<id>`) but renders them as a
  NON-clickable list and does NOT mark them inline in the article body.
- The SPA already has the exact deep-link plumbing: `openAnalysisInNewTab(q)` opens
  `/?analyze=<q>` in a new browser tab, and on boot `_hydrateCardCorpus()` reads
  `?analyze=` / `?corpus=` and hydrates the unified analysis window (`#an`) via
  `openAnalysisFor()` — the ONE universal opener (already used by the SPA's own keyword
  links, commodity ⊞, agenda rows, Home cards).
- The `#an` window has a **Keywords** subtab (`ooSubtabs`, `an-subtabs`).
- The backend already treats the keyword-click as first-class: `_resolve_count_keyword`
  does an EXACT normalised match, so "this keyword" means exactly the term clicked.

### Slice 1 — the basics (buildable now, small)
1. **Reader — clickable keywords**, two places, same target: (a) make the existing
   Keywords-tab list entries clickable; and (b) MARK the article's indexed keyword terms
   inline in the Read pane, each occurrence clickable.
   - **Grounding, not fabrication:** mark ONLY terms in the article's TRUSTED indexed
     keyword set (the `corpus-keywords?article_ids=` result the reader already fetches) —
     never a naive dictionary/text scan. Honest (deduced keywords, already labelled
     deduced in the reader) and bounded (the article's own small keyword set, one text pass).
   - A click → `window.open("/?analyze=" + encodeURIComponent(term) + "&tab=keywords",
     "_blank", "noopener")` — a new browser tab (matching the SPA's existing new-tab
     pattern). Seed the NORMALISED/canonical term (what the Keyword tab resolves on), not
     the raw surface form.
2. **SPA — land on the Keyword tab:** extend `_hydrateCardCorpus()` to honour a
   `&tab=keywords` param (or a dedicated `?kw=<term>`): after `openAnalysisFor(term)`,
   select the `#an` window's **Keywords** subtab via the `ooSubtabs` select API, so it
   opens "directly into the keyword tab" as asked. `?analyze=` alone already opens the
   window; this just picks the subtab.
3. **Guards:** a `test_repo_invariants` source-guard (reader emits keyword links to
   `/?analyze=…&tab=keywords`; the SPA deep-link honours `tab=keywords`); reader is
   browser-unverified per fork-3.

### Slice 2 — the stats hover (design; maintainer "not sure what it should show yet")
On hover (+ keyboard focus / touch long-press, mirroring the SPA's **#oo-tip** universal
convention, invariant #17 — the reader is standalone, so it needs a small local bubble or
a lightweight adoption of the same idea), show a bubble of REAL keyword stats, lazily
fetched per keyword. Candidates — ALL from existing endpoints, **counts only, no score,
method + caveat visible** (the non-negotiables):
- mention count (n) + distinct-article spread (this article vs the corpus) —
  `corpus-keywords` / `top`;
- recent trend (the disclosed window-vs-baseline RATE, never a momentum score) —
  `trending` / `trending-windows`;
- language breakdown + the ring TRANSLATION when the term is in a Wikidata-QID ring
  (original → translation, per the language-aware-keywords ruling) — `equivalence`;
- top co-occurring keywords (PMI as "association strength, not causation") —
  `associations`.
OPEN (maintainer to decide): exactly which of these the hover shows, and how much before
it clutters.

### Open questions / notes
- **Parity:** should keywords be clickable + hover-able in the SPA's analysis **Articles**
  list and **search results** too (not just the reader)? The SPA already has
  `openAnalysisFor` + #oo-tip, so parity there is cheap — decide when built.
- **New tab vs in-app window:** the reader is standalone, so a new tab is natural; a
  keyword clicked from WITHIN the SPA is smoother as an in-SPA `openAnalysisFor` spawn —
  pick per surface.
- **Marking mechanics:** all occurrences vs first only; multi-word / overlapping spans;
  case-insensitive surface match while seeding the canonical term.
- **Perf:** inline marking is a bounded pass over the article body against its own keyword
  set; the hover fetch is on-demand per keyword and must read via the article_id-indexed
  mention tables, NEVER a `keyword_mentions`→`articles` decrypt join (the codec
  column-order trap).
- **i18n:** any new chrome strings ship ×12; the SPA hover reuses the translated-title
  #oo-tip mechanism.

---

## Evidence-tiered cards — remaining slices

Slice 1 shipped (Card.trigger plain+math, Wilson/Katz CIs, 7 producers
instrumented). Remaining: instrument the other producers + recipes; the corpus
tier header (early/developing/established) on Home; power-style "what's missing"
inversions when a card does NOT fire; optional Benjamini–Hochberg once p-values
exist; the dismiss-with-reason local feedback loop and the card-diagnostics
export slice (the app's honest observational study of its own card quality).

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **four of the five named "remaining" items have shipped.**
> Corpus tier header: `src/briefing/producers.py:153` `corpus_tier`, tiers
> early/developing/established, rendered at `src/static/app-home.js:852`.
> Benjamini–Hochberg: `src/stats/fdr.py` + `src/signals/fdr.py`, already reused by the
> lunar screen and the flood/bury cards — not waiting on p-values. Dismiss-with-reason:
> `POST /api/signals/dismiss-reason` (`src/api/signals.py:235`). Card-diagnostics export:
> `home_card_diagnostics` (`src/api/diagnostics/corpus.py`), also a bundle member.
> GENUINELY OPEN: the power-style "what's missing" inversion when a card does NOT fire.
> (A warning for the next reader: `src/config/power_profiles.py` matches "power" and is
> an unrelated CPU/battery feature — not evidence either way.)

RULED 2026-06-12: caveats by design — visible by default, "informed consent" app-wide; translated hover bubbles carry the long form (layering, never hiding).

---

## Trans-language keyword equivalence — the LIVE-analytics layer

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/analytics/equivalence.py` merges rings inside grouped `top_terms`, `trending` and `associations`, language-qualified so a ring never fabricates a merge.

Groundwork shipped (language signatures in the diagnostics log; curated
`configs/keyword_equivalents.yml`; first 10 real rings from field log #1).
**WIRED INTO ANALYTICS 2026-06-16 (slice 1):** `src/analytics/equivalence.py` is
the live consumer the file always lacked — équivalents merge inside the grouped
`top_terms` (`/api/insights/top?group=true`), `trending`/`trending-windows`, and
`associations`/`graph` (keyword + family levels), so `fr:élection + en:election +
de:wahl` is ONE concept. Honesty held: a keyword joins a ring only when its
EFFECTIVE language matches the member's (stored `Keyword.language`, else the
dominant `language_signature` — the signature-supported join, so en-dominant
"main" stays out of the fr `hand` ring); per-language counts stay visible
(`language_breakdown` + `members`); a user `KeywordFamilyOverride` split keeps a
member out; `OO_KEYWORD_EQUIV=0` disables. `tests/test_keyword_equivalence.py`.
REMAINING: the cross-country case (split a ring's trend per source country); the
map view; surfacing `language_breakdown` in the frontend; the local LLM PROPOSING

> **Reality check 2026-09-16 (Q1141 = a, full depth):** `language_breakdown` IS surfaced in the frontend —
> `src/static/app-corpus.js:799-802` and `src/static/app-insights.js:550`. The
> cross-country split, the map view and the LLM ring-proposal are still open.


candidate rings (a human confirms) — the analyzer (PR #279) already emits ring
candidates from the diagnostics logs.

---

## Automated source discovery — the gated external channel

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/catalog/discover.py` + the world-discovery job (`discover_job.py`) + the citation channel (`src/discovery/cited_sources.py`). Every find still registers DISABLED for review; the auto-PROMOTION frontier is the part that remains (ruling B1, `PROMPT_04`).

Offline channels shipped (citation promotion + catalog refresh, staged
candidates, budgets, activity log). Still future, by ruling only after the
staging UX proves out: the **DuckDuckGo query channel** behind the off-by-default
external-lookup gate, clearly labelled "this query leaves your machine",
per-query logging, individually toggleable, budgeted.

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **BUILT, not "still future".** `src/services/duckduckgo.py` +
> `POST /api/sources/discover/topic` (`src/api/source_management.py:1348`), rate-limited
> `20/hour` (the budget), gated on `discovery_external_enabled` which defaults **False**
> (`src/safety/settings.py:61`) and refuses with a 403 naming the setting. The Settings UI
> (`src/static/index.html:2792-2806`) carries the sentence **"Your query leaves this
> machine."** — near-verbatim the copy this paragraph proposes. Worth keeping as a record
> of a design that was implemented exactly as written.
 Also future: running the
Wikidata catalog generator as a *scheduled refresh* instead of a manual script.

---

## Training & onboarding — two tracks (designed only)

Unchanged design, still unbuilt; revisit within 0.0.9:
1. **Autonomous in-app guidance** — first-run tour as dismissible Home cards
   reusing recipe deep-links; contextual "why" notes per tab (i18n-keyed); task
   recipes in the docs reader; an optional "are you set up safely?" checklist
   that informs, never gates. Guidance must teach the tool's LIMITS, not just
   features.
2. **Supervised training** — modular curriculum + facilitator guide (foundations
   → investigations → safety/opsec → ethics, the last two mandatory),
   train-the-trainer material, a synthetic exercise corpus, threat-model-first
   framing. In-repo and printable, never hosted.

> **Provenance note (2026-09-07).** The 2026-09-06 repo analysis listed the supervised-training track
> as recorded ONLY in PR #49 (item PRH-34). Re-checked: it is **not** lost — every element that item
> names (curriculum, facilitator guide, train-the-trainer material, synthetic exercise corpus, the
> safety self-check) is in point 2 above, and has been since this section was written. Recording the
> refutation rather than duplicating the item, because a second copy of a design is how two copies
> start to drift. The still-open half is that none of it is BUILT; `docs/ROADMAP.md` §4 carries the
> tracking row.

---

## Wikipedia as a first-class LIVING source — the law model (maintainer concept 2026-06-12; supersedes the earlier stub)

> **Cross-reference (2026-09-07):** this is the OLDER of the two Wikipedia sections (2026-06-12) and is kept because of what only it holds — the superseding auto-track ruling. The 2026-07-10 section at the top of this file is the newer framing (a versioned source = an Article + a linked revision trail); it does not replace this one.

> **Status re-check 2026-09-07 (b), the prompt-18 pass — G10 IS TWO QUESTIONS, NOT FIVE.** The five
> "QUESTIONS FOR THE MAINTAINER" below are gated as G10, and three of them are already answered **by the
> RULED block further down this same section**: Q2 (analytics mixing — same pools, YES), Q3 (version
> storage depth — per-revision FULL TEXT, and SHIPPED the same day) and Q4 (change feed — the
> watched-pages tracker IS the feed, with the superseding ruling turning that into `recentchanges` at
> edition scale). **Q1 (scope of dump ingestion) and Q5 (backups) are the two that remain open**, and both
> are sharpened by what has shipped since: Q1 is really "tracked entirely" versus "ingested entirely",
> which the tiering proposal under the superseding ruling already frames and which decides how much store
> Phase C must carry; Q5 now sits against a shipped backup engine that excludes `wiki_dumps/` from the
> corpus artifact BY CONSTRUCTION while a separate large-data folder backup can carry it. Recommended
> defaults exist in `QUESTIONS_FOR_THE_MAINTAINER.md` and are NOT taken here.
>
> **Also shipped 2026-09-07:** the version anchor (`Article.source_revision`) and the reader's route into
> the tracked-changes view, which the ruled block below asks for as "a DEDICATED tracked-changes TAB in
> the wiki-article UI" — the view itself was built in wave 5 and was reachable only from Settings.
> Whole-edition ingest remains stopped at the seam; see the Open queue entry for the measured gate.
>
> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **PARTLY SHIPPED and this is the section that carries the SUPERSEDING auto-track ruling** — do not read it as a duplicate of the 2026-07-10 section at the top of this file and do not merge the two (protocol rule 5). Watched pages DO become corpus Articles (`src/wiki/corpus.py`); whole-edition ingest from a downloaded dump does not, and stays P0-scale-gated.

**The maintainer's concept (recorded):** Wikipedia articles must be ingested
with the SAME aggregation rules as journal-sourced articles — rich metadata,
content deduction (when × where × who), keywords/mentions, reader, corpora
membership. The structural difference: journal articles are write-once;
**Wikipedia articles are AMENDABLE over time — like the law**. Every change
must be reliably traceable, with perfect audit control.

**Honest current state (code-verified 2026-06-12, the gap that surfaced the
concept):** downloaded dumps are FILES only — never parsed into the corpus;
no keywords, no mentions, no deduction. Only WATCHED pages get the
baseline → revision → diff → flag treatment (wiki_pages/wiki_revisions),
and those revisions are tracking records, not corpus articles either.

**Design map (assistant, same date):**
- **One identity, many versions** — generalize the law vertical's model
  (document → revisions with content hashes, observed_at, diffs): a wiki
  page is ONE corpus identity whose VERSIONS are first-class, append-only,
  hash-chained (the custody discipline). Never overwrite: an amendment is a
  new revision, the old text remains evidence.
- **Version-anchored analytics (the audit-control heart):** every keyword
  mention, deduction and analysis records WHICH revision it saw ("as of
  revid N"). Re-indexing on change updates the live layer while the
  revision trail preserves what any past analysis was looking at.
- **Dumps become an ingestion source**: stream-parse the downloaded XML into
  the SAME ingestion pipeline (idempotent per (wiki, title, revid); bounded
  batches; a visible job with progress in the task manager). The dump's
  revid is the version anchor; the watched-pages live checks then diff
  FORWARD from it.
- **Same rules, stated provenance**: wiki-derived articles carry
  source-type "encyclopedia" with the wiki + revid + dump-of date; the
  reader's two-class header (source-asserted vs app-deduced) applies
  unchanged; self-name suppression and stoplists apply unchanged.

**QUESTIONS FOR THE MAINTAINER (answer when convenient — deliberately not
asked mid-session, per instruction):**
1. **Scope of dump ingestion:** ALL pages of a downloaded dump (enwiki ≈
   millions — would dwarf the news corpus and strain the 2-core reference
   VM), or a chosen subset (watched pages + their categories + top-N +
   search-hit-on-demand)? A measured tier table would come first either way.
2. **Analytics mixing:** should wiki keywords flow into the SAME trend/
   association pools as news by default (volume would dominate), or ship as
   a per-source-type layer the user can merge/split (the per-language-counts
   discipline applied to source types)?
3. **Version storage depth:** full text per revision seen (the law model;
   storage-heavy at wiki scale) or baseline + diffs with periodic full
   checkpoints?
4. **Change feed:** does the watched-pages tracker become THE change feed
   for ingested pages (watch = ingest), or stay a separate monitoring layer?
5. **Backups:** dump-derived articles are reconstitutable from the dump
   file — carry them fully in oo-backup-2, or reference the dump + carry
   only revisions/deductions?

Interacts with: the database mandate (versions must ride backups
faithfully), When×Where×Who at ingest (deductions per revision), and the
task manager (dump-parse as a visible, cancellable job).

---

**RULED 2026-06-12 (the mandate made concrete; supersedes question 2 and
question 4 of this section — both answered YES):** Wikipedia articles appear
in GENERAL search results like any article; same keyword aggregator + same
When×Where×Who anchoring; the article PRESENTED is always the LATEST version
(default) with the change history available beneath it; an audit/track-change
ENGINE receives edits and materializes the latest version on demand; and the
wiki-article UI gains a DEDICATED tracked-changes tab — an interface for
scrolling through, discovering, exploiting and analyzing edits through time —
intuitive, genuinely smart, interactive, beautiful, and carrying every core
ethical principle (informed consent, math/science proof).

**BRIDGE SLICE SHIPPED (2026-06-12):** watched pages now enter THE corpus as
first-class articles — newest text (tracker-refreshed `latest_text`, revid
anchored, baseline fallback), one Article per page under a per-edition
"Wikipedia (xx)" source, bounded wikitext→plain strip (stated), indexed
through the one `index_article` hook so keywords + When×Where×Who follow
every edit; `POST /api/wiki/corpus/sync` backfills existing watchlists
locally. **The storage question (#3) is now the blocking one:** stored
revision diffs are truncated summaries, not reconstructable patches — past
versions cannot be materialized locally. Proposed default: per-revision FULL
TEXT (compressed; version-anchored analytics for free), with checkpoints+
patches as the lean alternative if storage proves heavy. The dedicated
tracked-changes tab is the named next slice (own session-grade attention).

**SUPERSEDING RULING (maintainer, 2026-06-12 — recorded for later, NOT
current work):** once a user has downloaded a language dataset (a dump), the
ENTIRE Wikipedia corpus of that edition is tracked **automatically — by
design and by default**. Per-article tracking is to be **retired**: "it will
not be used." The watch-a-page flow becomes unnecessary; downloading the
resource IS the consent-and-scope act.

*Filed comments & questions for when this is picked up (per instruction,
not asked now):*
1. **Scale honesty first.** "Track the entire edition" decomposes cleanly:
   the dump is the BASELINE for every page; the MediaWiki `recentchanges`
   feed is the DELTA stream (one polite poll covers the whole edition — no
   per-page requests). enwiki runs ≈80–160k edits/day; storing *metadata*
   for all of them is feasible on the reference VM (~tens of MB/day
   compressed), but per-revision FULL TEXT for the whole firehose is not.
   Proposed tiering (to confirm): metadata+flags for ALL edits; full text
   per revision only for pages that are IN the analytical corpus (cited by
   the user's articles, matching their keywords, or user-opened) — the
   corpus-drives-depth principle already adopted for weather.
2. **What does "tracked" mean for analytics?** All-pages keyword indexing
   of an entire edition = millions of articles through the extractor —
   likely a staged, visible, resumable job with disk/time estimates stated
   up front (the dump reader already proves local page access; indexing is
   the heavy half).
3. **Consent surface:** the download consent popup should SAY "downloading
   this edition starts automatic change-tracking for it" (one consent, the
   T15 pattern); the task manager shows the tracker as a visible job.
4. **Retirement path for per-article watching:** keep read-compatibility
   for existing watchlists (their data migrates into the edition-wide
   model); the Desk lesson applies — capabilities (flagged-edit review,
   ORES enrichment) survive the UI that exposed them.
5. **Politeness:** recentchanges polling cadence per edition, and whether
   Wikimedia EventStreams (SSE) is acceptable within the single-fetch-path
   ethics (it is HTTP, robots-checkable, one connection — likely yes).

## Custody key lifecycle — rotation, revocation, hardware-backed keys (PR #18, recorded 2026-09-07)

> **Recorded, not designed — and recorded because it existed NOWHERE.** PR #18 was closed unmerged and
> its content re-landed as `src/custody`, but three of its forward-looking notes did not travel with the
> code and were found only by reading the PR body in the 2026-09-06 repo analysis (item PRH, "the three
> closed-unmerged PRs"). Written down here so they are a design question a future session can pick up
> rather than an idea the project silently lost.

The shipped chain of custody (`src/custody/`) signs with a locally-generated Ed25519 key plus the
optional post-quantum ML-DSA layer, and anchors through OpenTimestamps. Three lifecycle questions it
does not answer:

1. **Key ROTATION.** There is no rotation path today: the signing key is generated once and used
   forever. Rotation matters here in the specific way it matters for a tamper-evidence log — a
   signature made under an old key must stay verifiable AFTER rotation, or rotating destroys the
   evidence value of everything signed before it. So the design question is not "how do we make a new
   key" but "how does a verifier learn which key was current when a given entry was signed", which is
   a transparency-log question, not a key-management one.
2. **A Key Revocation List.** The mirror of rotation: what a holder does when a key is believed
   compromised, and how a verifier finds out. The honest constraint is the standing one — this app has
   no server and no accounts, so any revocation mechanism has to work offline, from artifacts the user
   already holds, or it is theatre.
3. **Hardware-backed keys (YubiKey / TPM).** Attractive because it moves the private key out of the
   at-rest-encrypted corpus, and squarely inside the standing threat model's stated limit: at-rest
   encryption protects a seized or copied machine, never a compromised running session, and a
   hardware key is one of the few things that still helps in the second case. Would need a real
   dependency and a real "what happens when the token is absent" degrade path — the app must never
   refuse to open a corpus because a token is not plugged in.

**Nothing here is ruled.** All three touch the no-fabricated-security non-negotiable, so each needs its
own maintainer decision before anything is built; a half-built revocation surface is worse than none.

---

## Offline LLM kit (RM-08 release artifact)

A checksummed GitHub *release artifact* (never repo content): Ollama binary +
one small model, provisioned on a connected machine, carried by USB to
`~/.ollama/models`. The principled path for Tor/air-gapped operators (model
downloads don't work over Tor; inference is loopback and unaffected).

### In-app Ollama + model installer (maintainer ask 2026-06-13) — PROMOTED TO ACTIVE 2026-06-16

**Build now as a dedicated Settings SUBTAB** (the 2026-06-16 rulings Q7=B / Q8 / Q9 /
Q10 in CLAUDE.md apply): download + verify (checksum/signature) + RUN the official
per-OS Ollama installer behind consent + a VISIBLE elevation step (never silent); a
curated dated catalog PLUS a consented searchable live-ollama.com-library browse filtered
to app-applicable text-generation models that fit the measured hardware; pull / run /
remove streaming real bytes (task-manager jobs); the active model becomes a stored UI
setting; clearnet-via-the-ollama-process is disclosed at consent.

Settings should let the user **install Ollama and pull models from the GUI**
— no terminal. Design intent:

- A **Settings → LLM** panel: detect whether Ollama is installed and running
  (loopback probe, already done by `src/llm/ollama.py`); if absent, offer a
  guided install (download the official binary per-OS, checksum-verified,
  consented like any network action), then a model **catalog picker** (the
  existing date-stamped `CATALOG_AS_OF` catalog: size, RAM need, license,
  language coverage shown per model — never a quality score).
- **Pull progress is a task-manager job** (reuse the download subsystem /
  task-manager window from SCRAPING_AUTOMATION_PLAN.md — model pulls are just
  another download kind: queue, pause, progress, honest verdicts).
- **Honesty:** clearnet is a stated prerequisite for model downloads
  (non-negotiable: no bundling models in the repo, 100 MB limit); the
  Tor/air-gapped path stays the USB kit above. Hardware fit is **measured,
  never asserted** (probe RAM/cores, warn honestly before a too-big pull).
- **Guardrails:** the Ollama binary is fetched through the one guarded
  socket factory (consent + kill switch + checksum); inference stays
  loopback-only; nothing auto-installs.

---

## In-app self-update — keep the corpus and settings safe (maintainer ask 2026-06-13) — PROMOTED TO ACTIVE 2026-06-16 (MECHANICS ONLY)

**Build now: the gated snapshot→verify→staged-migrate→atomic-swap→rollback MECHANICS,
default OFF.** The 5 OPEN QUESTIONS below remain a maintainer ruling and are SKIPPED by
the unsupervised session — a fully verified auto-updater needs a maintainer-supplied
trust root / signing key, so it cannot be completed unattended.

"Can the app update itself through the GUI — download the updated GitHub
repo, launch the reinstall, keep the database and all settings safe?"
Yes, and it fits the existing reliability machinery. Designed-only; the
data-safety bar is the same as the backup/restore mandate ("if it's not
entirely reliable, it should not exist").

**The shape:**

- **Check** (consented, on-click, never silent): query the GitHub Releases
  API / the repo's tags for a newer version than the running one (version is
  single-sourced from pyproject — the comparison is honest). Show the
  changelog (`docs/CHANGES.md`) for what would change. Through the one
  guarded socket factory; off by default; zero-network boot preserved.
- **Pre-update safety net (non-negotiable):** before touching code, take the
  **signed oo-backup-2 artifact** (the shipped backup engine) of the corpus
  + custody + settings, and snapshot the current install (so a failed update
  rolls back to the exact prior tree). The user's data dir lives *outside*
  the code tree already, so code replacement never touches it.
- **Apply:** fetch the new release (checksum/signature-verified — we already
  sign artifacts; verifying our own releases is the same Ed25519 path),
  install into a new tree, run DB migrations **on a staged copy first** (the
  alembic-on-staged-files discipline already shipped — never migrate the live
  DB in place), verify (schema + FTS count + a boot smoke), then atomic-swap
  and relaunch. On any failure: roll back to the snapshot, surface the honest
  verdict, never leave a half-updated tree.
- **Settings & keys survive by construction:** settings/annotations/events
  are being migrated into DB tables (D1/D4 riders) which the backup already
  captures; signing keys are re-wrapped by the encrypt tool. The encrypted
  corpus is never silently decrypted across an update (the crown invariant).
- **Migration direction is forward-only and reversible-by-snapshot:** we do
  not promise down-migrations; we promise the pre-update snapshot restores
  the prior version byte-for-byte.

**Open questions (for maintainer):** (1) update channel — track the default
branch, tagged releases only, or a user choice? (2) signature trust root —
ship the maintainer's public key in-tree so releases are verified offline?
(3) auto-check cadence vs. fully manual? (4) for `curl|bash` installs vs.
git clones, does update re-run `install.sh` or do an in-place tree swap? (5)
how does self-update interact with the Open Commons Mirror's tamper-evident
ethos — should each update anchor its release hash?

---

## Geo / offline mapping (PROMOTED TO ACTIVE 2026-06-16)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **LARGELY SHIPPED.** The OSM region download manager (`src/geo/osm_downloads.py`) and the dependency-free in-browser `.osm.pbf` reader (`src/static/osmpbf.js`, the `OOPBF` global, wired from `app-map.js`) both exist — the no-WebGL ruling held. The temporal-map remainder (linear/log toggle, the event-places mention layer) is the open part.

Two pieces, both LOCAL-first and zero-network at boot:
- **OSM per-region download manager** — download OpenStreetMap extracts (e.g. Geofabrik
  region PBFs) managed EXACTLY like the Wikipedia dump downloads: its own task-manager
  job, files (no DB-writer contention), parallel, a reorderable single-download queue,
  per-job rate / % / ETA / pause / resume / prioritize / bandwidth-cap, and INLINE DATED
  size estimates (a bundled `OSM_SIZES_AS_OF` table + freshness test — the model-catalog
  pattern; NO N network probes at open) with one consented "refresh exact sizes" call
  through the guarded factory. Robots / kill-switch / honest-UA inherited; clearnet stated.
- **Hand-rolled offline vector map renderer** — render the downloaded extracts (and the
  existing bundled Natural-Earth coastline + gazetteer pins) with a LIGHTWEIGHT,
  HAND-ROLLED canvas 2.5D / CSS-3D approach — NO WebGL, NO Three.js, NO map-tile CDN
  (parity with the 3D-keyword-explorer fork + local-first). Deterministic; the temporal
  map's projection (`lon2x`/`lat2y`) is reused, not forked.
- **Temporal-map remainder:** the linear/log time-scale toggle (labelled ticks, no
  hidden warp) + feed the mention layer with EVENT-places (today it plots
  article-mention places only).

Honesty: an offline extract is a SNAPSHOT (dated, stated); never presented as live.

---

## Diagnostics channel — future slices

The keyword log + network log + debug bundle shipped. The pattern to extend
(maintainer↔assistant channel, always on-click, never automatic, counts and
structures never scores): per-vertical state snapshots (law/wiki/markets
tracking), the card-diagnostics slice (above), and field-log-driven catalog
pruning as a repeatable workflow.

---

## De-US-centring — the remainder (KEY POINT, first batch shipped 2026-06-11)

Remaining: run the Wikidata generator for the 73 named gaps (network step,
maintainer's machine — `scripts/catalog_coverage_report.py` prints the exact
targets); raise the located share (49% of domains carry no country); maintainer

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **both numbers are stale; the report was RUN rather than
> read.** `.venv/bin/python scripts/catalog_coverage_report.py` on 2026-09-16:
> **5,546 unique domains, 4,059 with a country (73.2% located, floor 70%)** and
> **Missing (51)**, not 73 — and the 70% concentration floor is now MET, where "49% carry
> no country" was the 2026-06-11 drafting baseline (`configs/catalog_targets.yml`'s own
> header records it as such). The 51 remaining are overwhelmingly micro-territories
> (Tokelau, Niue, Svalbard, Wallis and Futuna…). Two regions still read SHORT on the
> per-region country floor. The maintainer-ratification half is untouched and still owed.

ratification of the drafted `configs/catalog_targets.yml` floors; longer term,
extend the multilingual country-alias table from field logs.

---

## i18n completeness (ongoing)

The exact-match engine is sound; the long tail is tracked by
`scripts/i18n_report.py --audit-chrome` (burn down per-tab; Agenda first). Two
structural items from the audit: format-string support for composite strings
(`"${n} source(s)"` class, ~5% of chrome), and per-key translation provenance
(human-reviewed vs machine-drafted) in the locale `_meta`.

---

## Universal portability — Linux + Windows + macOS from ONE codebase (maintainer-ruled 2026-06-11)

**The ask:** available to all Linux, Windows and Apple users WITHOUT maintaining
three versions — a universal installer, a universal interface, and every fix
covering all supported OSes at once.

**Achievable? Yes — and the architecture already did the hardest part.** The
Console is a browser UI (universal on every OS today); the backend is Python
3.13 + FastAPI + SQLite (cross-platform by construction); the data directory is
already centralised (`src.paths`); assets/fonts are bundled. The honest
reframe of "universal installer": executable formats differ per OS — no project
escapes that — so the deliverable is **one codebase, one test gate, one release
action that emits all three installers automatically**. A bug fixed once is
fixed everywhere *by construction*, because CI proves the same code on all
three before any release exists.

**What is actually OS-specific today (audited 2026-06-11):** `install.sh` /
`launch.sh` (bash + whiptail), Linux `.desktop` launcher creation
(`src/diagnostics.py`, `src/safety/uninstall.py`), and two native-wheel
checkpoints to verify per-OS: `pqcrypto` (the optional PQC extra — Ed25519-only
fallback already degrades honestly) and the future SQLCipher driver (factor
this into the database batch's design!). Ollama exists on all three OSes; its
install path differs and the installer must adapt.

**The plan (phased, each honest and testable):**
- **P0 — CI matrix is the keystone.** Run the full suite on
  ubuntu + windows + macos runners. *The rule: an OS is "supported" when the
  suite is green there — no claim before that.* Fix what the matrix exposes
  (path separators, file-locking on Windows SQLite, signal handling). Cheap,
  do first; it converts "should work" into measured truth.
- **P1 — single-source installer.** Move the installer's LOGIC into the package
  itself (a `setup`/`doctor`-style Python command, written ONCE), leaving only
  two thin bootstraps whose sole job is "get Python, run the package installer":
  `install.sh` (POSIX) and `install.ps1` (Windows) — both wrapping `uv`
  (a single static binary per OS that provisions Python itself). The launcher
  layer becomes one Python module emitting `.desktop` (Linux) / Start-menu
  shortcut (Windows) / `.app` stub (macOS).
- **P2 — release automation.** A GitHub Actions release matrix builds and
  checksums per-OS artifacts from one tag. Honesty checkpoint: unsigned apps
  trigger Gatekeeper/SmartScreen warnings; Apple notarization and Windows
  signing cost money and identity — decide explicitly later, and document the
  checksum-verification path either way (this audience verifies hashes).
- **P3 — the PWA layer** (per the hosting stance) for interface install UX on
  every OS, the server still strictly local.

**Rejected paths, with reasons:** an Electron/Tauri wrapper (the UI is already
universal; a native shell per OS is exactly the triple maintenance the ruling
refuses); Docker as the primary path (wrong audience; fine as an extra);
bundling Python/runtimes in the repo (the 100 MB rule — release artifacts only).

---

## Hosting & mobile — the standing stance (ruled 2026-06-10)

> **Give away the software for free; never host the users' data.** No SaaS, no
> central server, no accounts, no telemetry. The forward path for reach is a PWA
> + one-click self-host (BYO-home tunnel as an option); centralized hosting is
> rejected. Any future mobile/remote-access work starts from this ruling.

---

## Voice-only mode — accessibility-first, useful to everyone (maintainer input 2026-06-12; designed-only, NOT committed work)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **Still designed-only** (verified: no STT/TTS surface in `src/`). Unchanged.

**The ask (maintainer, recorded):** a "voice only" mode designed for disabled
and handicapped users and useful for everyone. A big ask deserving deep
thought. It must carry **all the ethical constraints the GUI has** (informed
consent, honesty by construction, local-first). It must **not saturate** the
user with repetitive meta-information ("say X for more…") — rely on the
user's memory plus a single word, **"help"**, for contextual assistance.
Powered by **local models through/alongside Ollama** (speech-to-text and
text-to-speech exist today); users are guided through current technology's
limits (e.g. "don't speak until the listening tone"). Hardware limits and
prerequisites need serious thinking. Priority stays on current work.

**Design thinking (assistant, same date — a starting map, not a plan):**

- **The microphone is a consent surface.** Push-to-talk (or an explicit
  spoken session) is the default; never always-listening without a visible
  AND audible state. Earcons carry state honestly: one tone = "listening",
  another = "thinking", silence = "off". The webcam-light honesty rule
  applies verbatim: software can never equal a hardware mic LED, and we say
  so wherever the mode is explained. Hardware mute always wins.
- **Informed consent, spoken — once, not nagged.** Consequential actions
  (going online, deleting, merging) get a terse spoken consent with
  repeat-back ("Start a collection pass — say yes to confirm"), the voice
  analogue of `ensureOnline`. Caveats are spoken the FIRST time a surface is
  used in a session, then compressed to a single word marker; **"help"**
  re-reads the full contextual layer on demand.
- **One source of layered information.** The hover-bubble convention
  (invariant #17) and the voice "help" should read the SAME translated
  `title` strings — the GUI's layered-info corpus becomes the spoken
  assistance for free, ×12 locales by construction.
- **Honest tech-limits onboarding (spoken, once):** wait for the tone;
  numbers and proper nouns transcribe imperfectly; noisy rooms degrade
  recognition; per-language STT quality varies — the mode states which of
  the 12 locales its installed models actually support instead of implying
  parity (the language-parity honesty rule).
- **Local-only pipeline:** STT (Whisper-class), TTS (Piper-class), optional
  LLM intent parsing via Ollama — all installed like the offline LLM kit
  (clearnet stated as an install prerequisite; runtime stays loopback).
  Prototype path needs NO LLM: a small command grammar over the existing API
  (tabs, search, collect, readouts) + earcons; LLM intent parsing is a later
  layer, never a dependency for the basics.
- **Privacy:** audio is processed in memory and never persisted by default;
  transcripts are opt-in, stored like annotations (and then ride backups).
  NOTE: voice transcripts are PERSONAL data — the same no-recovery
  contingency recorded for newsletters applies here and must be revisited
  before transcripts ship.
- **Hardware prerequisites — measure, never assert:** concurrent STT + TTS
  (+ optional LLM) is the real budget; tiers must be MEASURED on reference
  shapes (the maintainer's 2-core Qubes VM is the floor: likely tiny-model
  STT with queued processing) and published as a minimum-spec table with
  method, not marketing numbers. Audio-stack portability (Linux/Windows/
  macOS) rides the universal-portability mandate; wake-word engines (e.g.
  openWakeWord-class, fully local) are optional and off by default.
- **Sequencing:** after the corpora/task-manager flagships; depends on the
  offline LLM kit (RM-08) for the principled model-install path. Candidate
  first slice: spoken readout of Home cards + search + "help", push-to-talk,
  one language, measured on the reference VM.


---

## IPCC as a source + prediction-tracking (maintainer concept 2026-06-12; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **Still designed-only** (verified: no IPCC ingestion path in `src/`). Unchanged.

**The ask (recorded):** ingest IPCC material as articles — reliable-seeming
but treated like ANY other source (the Wikipedia discipline: no assumed
authority), with the same When×Where×Who extraction. IPCC is climate-focused
and publishes MODELS/projections that may or may not come true: the app
could analyze **whether their anticipations were right after all**.

**Design thinking (assistant):**
- **Ingestion**: IPCC reports are large PDFs + HTML summaries on ipcc.ch —
  needs a PDF-to-text path (new capability; robots/politeness apply as
  everywhere). Chapters/sections become articles with full provenance
  (report, AR cycle, working group, chapter, page anchors).
- **Predictions as first-class dated claims**: the date extractor already
  finds future dates; a PREDICTION layer would store (claim text, horizon
  date/range, scenario label e.g. SSP/RCP, confidence wording AS PRINTED —
  the IPCC's own calibrated language, never our score).
- **The retrospective lens** (the maintainer's framing): when a horizon
  arrives, the promises-due pattern (shipped, 0.0.8) surfaces the claim with
  what the corpus + climate datasets show — co-occurrence and the record,
  NEVER a verdict; the reader judges. Scenario-conditional claims ("under
  RCP8.5…") must carry their condition — judging an unconditional miss on a
  conditional claim would be dishonest.
- **Data link**: the bundled climate dataset (El Niño episodes, shipped
  2026-06-12 with verification flags) is the first reality-series such
  claims can sit next to; more series (NOAA/Copernicus) only as
  provenance-carrying bundled datasets or official CSV feeds.
- **QUESTIONS FOR THE MAINTAINER (answer later):** which IPCC products
  first (AR6 SPMs? full WG reports? special reports)? PDF ingestion is a
  new dependency surface (pypdf?) — acceptable? Are predictions extracted
  automatically (lexical, noisy) or operator-curated from a suggested list?

## Agenda ↔ Wikipedia linking (maintainer ask 2026-06-12; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **Still designed-only** (verified). Unchanged.

Each agenda entry (astronomy, climate episodes, world events) can carry an
optional wiki page reference: one click opens the LOCAL wiki baseline (if
watched/ingested) or offers to WATCH the page (consented fetch) — never an
silent external jump (invariant #6/#7 apply). Builds on the
Wikipedia-as-living-source design; the event→page mapping ships as data
(per-locale page titles where they exist), with the usual provenance.


---

## Lunar-effects testing framework (maintainer concept 2026-06-12; series shipped, framework designed)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **Unchanged and correctly stated** — the astronomy series ships (`src/events/astronomy.py`); the testing framework is designed-only.

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **the 2026-09-07 banner above is WRONG and is kept as the
> finding.** The testing framework is fully BUILT and has been since 2026-07-03:
> `src/analytics/lunar.py` carries `circular_shift_test` (:132), `correlate_daily_series`,
> `correlate_keyword` and `lunar_screen` (:246) importing `benjamini_hochberg` from
> `src/stats/fdr.py` (:263) — i.e. every bullet this section lists as "designed". It has a
> REST endpoint (`GET /api/insights/lunar-correlation`, `src/api/insights.py:1530`) that
> REFUSES an undeclared single-term test, an Insights subtab (`#ins-lunar`,
> `src/static/index.html:1374`) whose "Declare first: what do you expect?" select
> (`:1390`) enforces pre-registration in the UI, and ×12 locale strings. The
> pre-registration control shipped 2026-09-09 — TWO DAYS AFTER the banner that calls the
> framework unbuilt. This is the recorded failure mode: a re-check phrased in the design's
> own vocabulary misses an implementation that solved the problem another way.


**The ask (recorded):** people around the maintainer are certain the moon
affects mood; old agricultural practice plants/harvests by waxing/waning.
The app should let users TEST such concepts against large datasets of
potential correlations between astronomical events and earth events.

**SHIPPED same day:** the daily lunar-phase series
(`/api/events/astronomy/lunar-series`): synodic age, illuminated fraction
(age approximation, ~2% — method stated), waxing/waning flag — one honest
variable derived from the verified Meeus engine, carrying the
correlation≠causation caveat in its own payload.

**The framework (designed; the scientific discipline is the product):**
- Correlate ANY daily series in the app (keyword mention volume, article
  counts, hazard counts, commodity prices) against the lunar series:
  Pearson/Spearman + a phase-bucket contrast (full±2d vs new±2d), always
  with n, p-value, effect size, method — the existing /api/analysis tools.
- **Multiple-comparisons control is NON-OPTIONAL for screening**: testing
  many series against the moon guarantees spurious hits; a screening run
  must apply Benjamini–Hochberg FDR (already queued for evidence tiers) and
  SAY how many tests were run. One-off tests state the same risk.
- **Pre-registration spirit**: the UI invites the user to state the
  hypothesis (which series, which phase contrast, which window) BEFORE
  running; the report records it verbatim (the methods-appendix pattern).
- **The honest posture**: the app neither endorses nor debunks — it runs
  the user's test on the user's data and reports real statistics. Published
  large-N studies on lunar effects (sleep, mood, births) mostly find null
  or tiny effects; the app must NOT bake that prior in — the user's corpus
  speaks for itself, with the stats discipline keeping it honest.
- Agricultural calendars (waxing/waning planting rules) become testable the
  same way once yield/series data exists locally; the lunar series is the
  shared substrate.

---

## Worldwide official-statistics ingestion (maintainer concept 2026-06-12; designed-only)

> **Cross-reference (2026-09-07):** the historical PRECURSOR (2026-06-12) of *"Statistical-data ingestion + diversified honest visualization"* (2026-06-25) further down. Kept because it records the producing-state / vintage / comparability-guard rulings in their original form.

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/stats/` carries the agency directory, the SDMX/World-Bank parsers, the vintaged `StatFigure` store and the triangulation that shows producers side by side and never averages them. The `controversial` verdict this section proposes was REMOVED by the 2026-06-19 ruling 50 — a producer is a stanced source stated as a descriptive caveat, never a verdict label.

**The ask (recorded):** ingest government and international statistical data
worldwide — BLS (US), INSEE (France), Eurostat (EU), the World Bank, the
IMF, and deliberately also agencies tied to BRICS, Africa, and the
forgotten parts of the world. ALL statistical data is treated as
controversial and possibly politically oriented — like any other source —
with data source, date, and the producing state on every figure. The
approach must be mathematically oriented, scientifically sound, and
ethically impeccable.

**Design map (assistant, same date):**

1. **Source skepticism as schema.** Every series datapoint carries:
   producing agency, producing STATE or bloc, publication date, methodology
   reference (the agency's own published definition), unit, and the
   adjustment flags below. No series is ground truth; an agency's number is
   an ASSERTION with provenance — the reader's two-class discipline
   (asserted vs deduced) extends naturally: here everything is asserted,
   and BY WHOM is always one glance away (hover convention).
2. **Vintage honesty (the revision problem).** Official statistics are
   REVISED — GDP and employment figures change after first publication, and
   the revisions are themselves politically interesting. Store VINTAGES:
   the value as-published on each publication date (the law/wiki versioning
   model again — one identity, append-only versions). "What did the agency
   say X was, as of date D" becomes answerable; silent overwrites never
   happen.
3. **Comparability guards (the epidemiological discipline).** Definitions
   differ across producers (unemployment ILO vs national; deficit
   Maastricht vs national accounts). Cross-country/cross-agency charts must
   FLAG definitional mismatches and adjustment mismatches — seasonally
   adjusted vs raw (SA/NSA stated per series), index base years, nominal vs
   PPP, calendar effects — instead of silently comparing incomparable
   denominators. A comparison the data cannot support renders with the
   warning, or not at all.
4. **Acquisition: official machine-readable endpoints FIRST, scraping
   last.** SDMX (Eurostat, IMF, OECD, ECB, BIS), the BLS API, the World
   Bank API, INSEE's API — the markets CSV-feed pattern generalizes
   (catalog-driven configs/stats_sources.yml, per-feed robots/policy
   verdicts, transport-aware failures, retry discipline as shipped in T4).
   HTML scraping only where no machine endpoint exists, under the same
   EthicalFetcher rules.
5. **De-centring applied from day one.** The catalog deliberately includes
   BRICS-tied producers (IBGE, Rosstat, NBS China, MoSPI India, StatsSA),
   African national statistics offices + AfDB/UNECA, Pacific/Caribbean
   community statistics — and the coverage REPORT discipline (the
   de-US-centring acceptance metric) extends to the stats catalog:
   per-continent producer coverage is measured, gaps named.
6. **Triangulation, never averaging.** The same indicator from multiple
   producers (IMF vs national office vs Eurostat) renders SIDE BY SIDE with
   per-producer provenance — divergence is a SIGNAL to investigate, never
   noise to smooth away (the conflicts-keep-both rule from the merge
   engine, applied to statistics).
7. **Forecast tracking.** Agencies publish PROJECTIONS (IMF WEO, OECD
   outlooks, central-bank forecasts). These join the prediction-tracking
   lens designed for the IPCC: claim + horizon + conditions as printed;
   when the horizon arrives, projection sits next to outturn — the record
   speaks, the app never issues a verdict.
8. **Statistical hygiene everywhere:** SI/metric + the shared smart
   formatter; n and method on every aggregation; correlation screens
   against news/keywords inherit the lunar framework's rules (FDR control
   mandatory for screening, stated test counts, pre-registration spirit).
9. **Storage:** series generalize the commodity-price substrate (symbol →
   indicator code; market → producer), so the chart toolkit, the corpora
   correlation entries and the backup engine apply unchanged.

**QUESTIONS FOR THE MAINTAINER (answer later):** which producers/indicators
first (a starter set: CPI, unemployment, GDP, population from ~10 producers
across 5 continents?); vintage depth (all revisions vs first+latest);
SDMX needs an XML/JSON parser dependency — acceptable; storage budget at
the reference VM scale.

---

## Open-Meteo weather context — the When×Where corroboration layer (maintainer concept 2026-06-12; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SLICE 1 SHIPPED (2026-06-12).** `src/analytics/corroboration.py` scans locally and emits suggest-to-fetch cards that state they made no network call; `src/api/weather.py` performs the ONE bounded consented fetch. Anomaly baselines, signal-keywords and the reader row remain.

> **Reality check 2026-09-16 (Q1141 = a, full depth):** **"signal-keywords" do NOT remain — they shipped**
> 2026-07-03/07-08, two months before the banner above:
> `src/analytics/weather_signals.py` (`derive_weather_signals` :74,
> `refresh_weather_signals` :173) with `GET /api/signals/weather-signals` and
> `POST /api/signals/weather-signals/refresh` (`src/api/signals.py:334,346`). The other
> two DO remain and are correctly stated: the anomaly baseline is explicitly deferred
> (`weather_signals.py` always returns `"checked": False`), and the article reader
> carries no weather row.


**The ask (recorded):** ingest Open-Meteo data into the when/where/who
approach — when articles talk about a drought, the claim might be checked
against this additional source. Keywords extracted from the DATA
automatically, associated with dates and locations; present in the back,
brought to the user's attention.

**HONEST OPINION FIRST (assistant, as asked):** "ingest the entire dataset"
is the one part to amend. Open-Meteo's historical archive is a global,
hourly, multi-variable GRIDDED REANALYSIS (ECMWF ERA5-based) — terabytes;
mirroring it contradicts local-first on the reference 2-core VM and would
duplicate a public archive for no analytical gain. The RATIONAL inversion:
**the corpus drives the weather, not the reverse.** T12 just persisted
exactly the keys needed — article_mentioned_places × mentioned dates — so
the app fetches bounded (place, window) SLICES on demand, caches them
locally, and grows its weather shadow only where the corpus looks. Value
stays, cost collapses, and every cached slice is provenanced.

**Honesty constraints specific to this source:**
- Open-Meteo historical = REANALYSIS: a model assimilating observations,
  not raw station readings — provenance must say "ERA5 reanalysis via
  Open-Meteo, grid ~25 km (11 km ERA5-Land)", and grid-cell vs city-point
  mismatch is stated.
- **"Confirm" is the wrong verb** — the layer CORROBORATES or shows
  tension, never confirms: "12 articles mention drought in X during May;
  the reanalysis shows precipitation at 31% of the 1991–2020 baseline over
  the prior 90 days (method, n)". Consistency of evidence, not truth.
- Anomalies, not raw values: drought-like signals need a STATED baseline
  (e.g., 1991–2020 climatology) and window; raw millimetres mislead.

**Keywords FROM data (the automatic extraction, ruled by explicit rules):**
threshold crossings on anomaly series generate DEDUCED signal-keywords —
"drought-conditions", "heat-anomaly", "extreme-precipitation" — each
carrying the exact rule note ("precip < 40% of baseline over 90 d"), the
(date, place) anchor BY CONSTRUCTION, extractor="open-meteo-derived", and a
distinct kind ("signal") so they never silently mix with text-extracted
keywords; ×12 display names via the locale mechanism. The When×Where×Who
joins then come free: text says drought (WHO said it) × data shows deficit
(measured) — the convergence engine's first cross-domain corroboration pair.

**Surfacing (back-stage by default, attention when it earns it):**
- The READER's deduced block gains a "weather context" row for articles
  with place+date (cached slice; consented fetch when absent).
- A Home producer: corpus-claim × data-signal co-occurrences ("drought
  mentions cluster in X while the deficit signal is active") — counts, n,
  method, the correlation≠causation line; CardSchemaError discipline.
- The temporal map can overlay the signal layer; the corpus window's Trend
  tab can overlay the anomaly series (ooChart multi-series exists).
- Never auto-fetched at boot; the collect pass gains an OPT-IN weather
  layer; every fetch is a visible job under the consent framework; the
  socket perimeter extends via the guarded path, not a new importer.

**QUESTIONS FOR THE MAINTAINER (answer later):** variables first
(precipitation, temperature, soil moisture?); baseline period (1991–2020?);
cache budget per corpus place; ToS posture (Open-Meteo is free
non-commercial, no key — fits, but stated); should signal-keywords feed
trends by default or as a toggleable layer (the wiki-mixing question again)?

**SLICE 1 SHIPPED (2026-06-12, maintainer-asked same day): the
if-this-then-SUGGEST corroboration cards.** A curated multilingual
climate-event vocabulary (`configs/corroboration_rules.yml`, provenance
in-file) is matched — locally, zero network — against indexed keywords ×
T12 place mentions × article dates; a qualifying cluster (≥3 articles, one
place, one window) produces a Home card in the *investigate* bucket that
OFFERS the check: "N articles mention drought near X in window W —
independent weather data could corroborate or challenge this." The fetch
happens only from the card's button, behind the one consent popup, as ONE
bounded (place, window) reanalysis slice through the single ethical fetch
path (kill switch, robots fail-closed, protected-mode proxy inherited);
results render per-variable (one chart per unit — mixed units on one axis
would be a fabricated comparison) with the CC BY 4.0 attribution, the
reanalysis-not-station-truth note, and the cache disclosed. Failures come
back as the T4 transport verdicts. This is the consent-first precursor of
the co-occurrence producer designed above: the producer never fetches; the
user always chooses.

---

## The Open Commons Mirror — a SISTER PROJECT (maintainer vision 2026-06-12; recorded, NOT committed work)

**The vision (maintainer, recorded):** if computing and storage were not a
limitation — a server-based approach where ALL cumulative open data is
reliably stored, with a reliable interface to the copied-and-guaranteed raw
data, carrying every tool this app has and will have; a web-based UI *and*
the offline local-first app over the same corpus; ambition explicitly on
the scale of archive.org, as a SEPARATE project branched from this one; a
business plan and fund-raising if that is what permanence costs. Intent,
verbatim in spirit: *bring the world an honest, unbiased, truth-seeking
tool that incorporates as much open data as possible and helps users figure
out what the truth is about events and the reality surrounding them.*

**The RELIABLE-MEMORY pillar (maintainer, 2026-06-12 — the project's
deepest stated intention, now told):** citizens cannot indefinitely trust
all governments with their data; data must be protected from manipulation
and tampering, voluntary or involuntary. A printed book, re-read years
later, is the same book — print cannot be silently rewritten. Digital data
on editable media is **unreliable by nature, not by design**; in this era
History — capital H, the science of understanding and deducing what
actually happened — needs a memory that cannot be quietly edited. The
local/offline design of THIS app was always the untold half of that
intention: a copy outside anyone else's reach, able to confront the web
when the web changes. "History is written by those who win wars" — the
project exists so that stops being true for the foreseeable future.

### Honest opinion (assistant, as asked — agreement first, then two amendments)

The vision is sound and the timing is right: the app's entire discipline
(provenance on every row, custody chains, signed evidence, vintages,
fail-closed ethics) IS a preservation architecture in miniature. But two
framings need amending to keep the project honest with itself:

1. **"The one and only source of reliable information" is the wrong target
   — on the project's own ethics.** A single authority is a single point of
   failure (technical, legal, governance) and a single point of CAPTURE —
   the exact structure the app's anti-single-origin/triangulation rules
   exist to detect. archive.org is the cautionary tale as much as the
   model: one organization, one jurisdiction — lawsuits (Hachette v.
   Internet Archive), a 2024 breach and DDoS, one board between the record
   and whoever wants it changed. The honest reformulation: **the most
   VERIFIABLE mirror, not the only one** — a federation where trust comes
   from anyone's ability to recompute the hashes, not from the operator's
   reputation. Aim to be the reference implementation and the first node,
   and to make node #2 trivially cloneable. "One and only" wins by
   monopoly; a commons wins by reproducibility. The METHOD is the ethics.

2. **The hosting non-negotiable survives intact — because OPEN data and
   USER data are different objects.** The ruling "give the software away
   free; NEVER host the users' data" is not contradicted by a mirror of
   PUBLIC open data (feeds, dumps, statistics, archives). The line to keep
   bright forever: the mirror stores what was already published to the
   world; user corpora, watchlists, annotations, queries stay local —
   the mirror must never even SEE them (verification must be possible by
   downloading, never by uploading the user's state). A sister project, a
   separate repo, a separate threat model; this app remains complete
   without it.

### The printed-book property, formalized (the math-based approach asked for)

Digital permanence is not achieved by trusting better hardware; it is
achieved by making tampering DETECTABLE first and IMPRACTICAL second.
Each mechanism below is standard, public mathematics — no novelty risk:

- **Tamper-EVIDENT (detection):** every object stored under its
  cryptographic hash (content addressing): any single-bit change changes
  the name. Collision resistance of SHA-256 is the printed page.
  *The app already does this* (article hashes, backup manifests).
- **Attribution:** signatures over manifests (who vouched for this capture,
  when) — the custody-chain discipline, generalized.
- **Append-only by proof, not by promise:** a Merkle-tree transparency log
  (the Certificate Transparency model, RFC 6962): inclusion proofs ("this
  capture is in the log") and consistency proofs ("today's log extends
  yesterday's — nothing was rewritten") are O(log n) and publicly
  checkable. Rewriting history then requires forking the log in front of
  every witness who holds an old root hash.
- **Tamper-RESISTANT (impracticality):** independent replication — LOCKSS'
  literal insight, "Lots Of Copies Keep Stuff Safe": one library's book
  can be doctored or burned; ten thousand copies across independent
  custodians cannot all be. Every local-first install of THIS app is
  already one such copy of what it captured. Witness cosigning (multiple
  parties co-sign log roots) makes a silent fork require collusion.
- **Existence-before-T:** anchoring log roots in external timestamp
  systems (OpenTimestamps-style) proves a capture existed before a date
  without trusting the mirror at all.
- **Against INVOLUNTARY tampering** (bit rot, media death, format
  obsolescence — decay is also an editor): scheduled fixity audits
  (re-hash and compare, statistically sampled), erasure coding across
  media and sites, format migration with the original bytes kept forever
  alongside any migrated rendering.
- **Vintages, never overwrites:** the law/wiki/official-statistics model
  generalized — a changed upstream is a NEW version next to the old one;
  revisions are evidence, deletion is an event to record, not perform.

**Honest limits, stated up front (no fabricated security — the ledger
rule applies to archives too):**
- The mirror proves *"source X published bytes B at time T"* — never that
  B is TRUE. Capture-time provenance is not veracity; propaganda archived
  perfectly is still propaganda (the triangulation tools exist for that).
- Nothing proves what existed BEFORE capture began; the record starts
  when the recording starts. (Reason to start early; not a flaw, a fact.)
- Signatures prove who signed, not that the signer was honest; the trust
  root is people and process — publish both.
- A single jurisdiction can compel one operator; only multi-jurisdiction
  federation answers that, and even it bows to coordinated force. The
  claim is "tampering is detectable and expensive", never "impossible".

### Blockchain — the maintainer's initial intention (recorded 2026-06-12)

**Recorded:** the long-term server approach was initially conceived on
**blockchain technology**, for tamper-proof reliability. The instinct is
right — and the honest engineering read keeps it useful:

- **The math above already IS blockchain-class.** Hash chains, Merkle
  trees, signed append-only logs, agreement on the current head — a
  permissioned blockchain and a witness-cosigned transparency log are
  close cousins; Certificate Transparency is essentially "a blockchain
  without the token": named, accountable witnesses instead of anonymous
  consensus. Choosing the transparency-log formulation is choosing the
  same cryptography with fewer moving parts, not rejecting the idea.
- **The strongest, cheapest blockchain use: ANCHOR INTO one, don't run
  one.** OpenTimestamps-style commitment of the log's root hash into
  Bitcoin (and optionally other public chains) buys existence-before-T
  proofs backed by a security budget (the chain's accumulated work) this
  project could never fund itself — no tokens, no validators to govern,
  one cheap transaction anchoring unlimited documents per batch, and the
  proof verifies forever without trusting us OR the timestamping service.
- **A DEDICATED chain is the option that must justify itself, not the
  default.** The data cannot live on-chain either way (terabytes — every
  chain design stores hashes and keeps bytes off-chain, which is exactly
  the content-addressed store + log above). Proof-of-work at small scale
  buys no security; proof-of-stake imports governance-by-wealth; a
  permissioned BFT chain among known institutions ≈ witness cosigning
  with extra machinery. The scenario that would genuinely demand a chain
  — Byzantine agreement among mutually-distrusting anonymous operators —
  is not the federation described here (named libraries, universities,
  press organizations). Revisit if that changes.
- **Wording discipline regardless of substrate** (the no-fabricated-
  security rule applies to marketing too): the public claim is "tampering
  is publicly DETECTABLE — proofs anyone can recheck — and practically
  infeasible to hide", never "tamper-proof"/"impossible". No real system,
  blockchain included, earns the absolute.

### Relation to this app (the bridge, both directions)

- This app's users form the distributed library: opt-in, consented
  **capture contribution** (what a user chose to collect, minus anything
  personal, license-permitting) could seed the mirror — design later,
  consent-first, default OFF, nothing leaves without an explicit act.
- The mirror gives this app: a **verify-against-mirror** action (does my
  copy's hash match the public log? — divergence is a FINDING, the
  confront-the-web intention made one-click); a remote corpus backend
  CHOICE for users who want breadth beyond local disk (pointed at any
  node, self-hostable); and bulk open-data slices (the Open-Meteo /
  official-statistics scale problem) served from infrastructure built
  for it.
- Everything already shipped that generalizes: oo-backup-2 signed
  manifests + Merkle roots, custody chains imported verified-not-trusted,
  staged migrations, the vintage model, robots-first ethical acquisition.

### Sustainability (the business plan asked about, honestly)

Permanence is an endowment problem, not a revenue problem. Aligned models:
nonprofit foundation + open membership; grants (digital-preservation,
journalism, internet-health funders — e.g. NLnet/NGI-class, press-freedom
funds); memberships/donations (the Wikimedia/IA pattern); paid SERVICES
never paid DATA (priority API lanes, hosted analysis compute, support —
the data itself stays free forever, snapshots torrentable). Misaligned:
VC equity (exit pressure contradicts a permanence promise), advertising,
anything that monetizes reader behavior. If funds are raised, the
permanence promise must be structural (endowment, data escrowed across
independent nodes), not a pledge. Publish the business plan in the open.

### Node 0 — the maintainer's own machine (maintainer addition 2026-06-12)

**The decision recorded:** the maintainer offers a personal computer as the
first server — a cheap way to have a local solution, accessible through the
web, with **air-gapped, future-proof backups**; the whole idea lives in a
**NEW repository, a fork of this project — created only once the current
project is MATURE** (the maintainer's own sequencing gate; V0.1-and-beyond
comes first, the fork waits).

Why node-0-at-home is actually the RIGHT first step, on the project's own
terms: it proves the entire stack (capture → content addressing → signed
log → snapshot export → independent verification) at zero infrastructure
cost, and a self-hosted node is the purest expression of "we control our
copy". The **air-gapped backup is the strongest layer in the whole design**
— an offline disk cannot be remotely tampered with at all; it turns the
printed-book property literal (write, disconnect, shelve; fixity-check on a
schedule). Honest implications to design for, stated now so they are never
surprises:

- **Residential hosting realities:** asymmetric upload bandwidth, ISP terms
  (many forbid servers on consumer lines), dynamic IP, power/uptime — fine
  for node 0 + snapshot seeding (torrents tolerate downtime by design),
  wrong for "the" always-on public endpoint. Publish SNAPSHOTS + log roots
  rather than promising 24/7 interactive service from a home line.
- **Exposure:** a public server on a home connection points the world at
  the maintainer's house — IP, DDoS surface, and the personal-liability
  question land on one person. Mitigations to weigh: a cheap tunnel/CDN
  front (changes the trust story — state it), publishing through an
  existing host (torrent + IA + university mirrors) while the home machine
  stays the SIGNING origin, and moving legal exposure to a foundation
  before the node is loud. The home machine as quiet origin-of-truth +
  public distribution elsewhere is the sane v0 split.
- **Security posture for the box itself:** the server hosts OPEN data +
  signing keys — the keys are the crown jewels, not the data; keep signing
  on an offline/air-gapped step where practical (sign snapshots, then
  publish), so even a compromised web-facing box cannot rewrite history
  silently (the log + external witnesses catch it).
- **The fork inherits the constitution:** robots-first acquisition, honest
  provenance, no user data EVER (the web UI it serves must work without
  accounts; analytics-free), GPL, the no-fabricated-security rule — the
  fork is a deployment shape, never an ethics fork.

### QUESTIONS FOR THE MAINTAINER (answer when the sister project starts)

1. **Scope of "all open data" v1:** news feeds + Wikipedia dumps +
   official statistics + weather reanalysis are four very different
   beasts (size, license, churn). Which corpus FIRST proves the model?
2. **Legal home:** which jurisdiction(s) for the foundation and the first
   nodes? (This decides more about tamper-resistance than any algorithm.)
3. **Licensing posture:** mirror only license-clean open data, or also
   robots-permitted news HTML the way the local app does (a much harder
   copyright position at public scale)?
4. **Federation protocol:** plain rsync/torrent snapshots first (boring,
   provable), or content-addressed p2p (IPFS-class) from day one?
5. **Name and relationship:** branded as Open-Omniscience infrastructure,
   or a neutral commons several apps (including non-OO tools) can cite?
6. **The first witness set:** which independent parties co-sign log roots
   at launch — universities, press-freedom orgs, libraries?
7. **Node 0 specifics (added with the self-hosting decision):** which
   machine/OS and disk budget; tunnel/CDN front vs direct exposure vs
   quiet-origin+public-mirrors; the air-gap rotation cadence (how many
   disks, how often, stored where); and what "current project is mature"
   means concretely — the V0.1 RC gate, or a later milestone?
8. **Blockchain anchoring (added with the blockchain intention):** which
   public chain(s) to anchor log roots into and at what cadence
   (OpenTimestamps batches make daily anchoring ~free); and is there any
   concrete federation scenario — mutually-distrusting anonymous
   operators — that would justify a dedicated chain over witness-cosigned
   transparency logs?

> **See also (2026-09-28):** the swarm question — sharing fetches between users to spare the newsrooms'
> servers — re-opened question 4 and question 8 on their merits and added a candidate FIRST service for
> the mirror that is three orders of magnitude cheaper than mirroring bytes: a public transparency log of
> signed article receipts (the *article ledger*), with the maintainer's "blockchain for information data"
> platform reading examined in its §5.1. Memo and question round (`PS01`–`PS16`, unanswered):
> [`docs/design/SHARED_FETCH_ETHICS_AND_ARTICLE_LEDGER_2026-09-28.md`](design/SHARED_FETCH_ETHICS_AND_ARTICLE_LEDGER_2026-09-28.md).
> Nothing above is amended by it; the eight questions stand.

---

## User-centric reflections — scenarios, contradictions, deduced features (maintainer-asked 2026-06-12)

> The brief: step back from the build queue, reason from USERS — especially
> users *without* a scientifically sound approach — through contradictory,
> critical reflection, and deduce what the app still owes them. Companion
> piece: `docs/audit/07_TRANSVERSAL_AUDIT_V01.md` (the systems half).
> **THE ACTION PLANS live canonically in
> `docs/archive/releases/V01_ALPHA_ACTION_PLANS.md`** — both plans in full, every
> step with its rationale + commentary + acceptance criteria, plus the
> maintainer's verbatim commission for recall. This section keeps the
> REFLECTIONS (scenarios + contradictions) the plan was deduced from.

### The scenarios reasoned from

- **S1 — The journalist** (the design persona): traces a claim to its
  origin, exports signed evidence. Well served by custody/lineage/links;
  still lacks a CLAIM-level workspace (the unit of an investigation is a
  claim, not a keyword).
- **S2 — The curious citizen** (the maintainer's stated focus): arrives
  with "I saw X — is it true?", no method training, no patience for
  statistics. TODAY the app answers with instruments (trends, cards,
  corpora) but not with a GUIDED PATH from question to defensible answer.
  This persona carries the app's biggest risk AND its mission.
- **S3 — The researcher/analyst:** wants reproducibility, method notes,
  exports, multiple-comparison discipline. Mostly served; needs versioned/
  saved analyses ("what I ran, on which corpus state").
- **S4 — The at-risk user:** safety mode, Tor honesty, at-rest encryption
  exist; needs workflow-level guidance more than more switches.
- **S5 — The educator/student:** the app is a media-literacy instrument
  that doesn't yet know it — guided comparative exercises are one recipe
  away.
- **S6 — The non-Anglophone / Global-South user:** 12 locales and
  de-US-centring help; the deeper gaps are analytical (see audit: tone
  analysis is English-only; CJK keywords effectively absent).

### The contradictions faced honestly

- **C1 · A sample sold as a world.** Local-first means every corpus is a
  SAMPLE shaped by one person's choices, while the app's promise sounds
  like "the world as it really is." The tension is permanent; the cure is
  not more data but PERMANENT VISIBILITY of the sample's shape.
- **C2 · A bubble-amplifier wearing honesty labels.** The user picks the
  sources; the analytics then faithfully describe the bubble. Method
  labels do not break the loop — only making the corpus's skew IMPOSSIBLE
  TO MISS does (and even then, gently: selection stays the user's).
- **C3 · No verdicts, but users came for verdicts.** Refusing trust scores
  is right and non-negotiable; S2 still deserves an ANSWER-SHAPED output.
  The resolution: answer with a structured EVIDENCE TRAIL (who claims,
  how independent the paths are, what corroborates, what tenses, what is
  missing) — a verdict's rigor without a verdict's arrogance.
- **C4 · Caveats by design vs cognitive room.** Already ruled (layering,
  hover bubbles); the remaining duty is rhythm: first-contact surfaces
  must breathe, depth one hover away.
- **C5 · Words are not meaning.** Lexical extraction counts "no drought"
  as a drought mention, counts quotation as endorsement, and misses
  sarcasm entirely. Cheap fixes don't exist; HONEST LABELING and modest
  heuristics (negation windows, quoted-speech flags) do.
- **C6 · Every consented fetch is also a disclosure.** Fetching weather
  for the places your corpus mentions tells the weather host what your
  corpus mentions. The consent popup names the action; it should also
  name THE SHADOW (what the queried host could infer).

### Deduced features (Action Plan A — the user-guidance track)

A1. **The Claim Workspace** *(flagship; S2/S1; resolves C3).* One entry:
    paste/select a claim → the app walks a stated pipeline: ① find related
    corpus articles (FTS) → ② group them by INDEPENDENCE (lineage + shared-
    origin links: three echoes of one wire = one path, said) → ③ timeline
    of who-said-what-when → ④ corroboration offers (weather now;
    statistics/IPCC later; each consented) → ⑤ the "what's missing"
    checklist (which countries/languages/source types are silent; what
    data WOULD discriminate the claim) → ⑥ export the trail (signed).
    Every step carries its method sentence; the output is an evidence
    trail, never a verdict. Most of the machinery exists — this is
    composition, not invention.
A2. **The corpus passport.** A constant compact strip on every analytics
    surface: n articles · sources · countries · languages · date-span of
    WHAT THIS VIEW WAS COMPUTED ON (resolves C1; extends the n-shown
    discipline from numbers to identity).
A3. **"Your lens" view** *(resolves C2).* One dedicated surface unifying
    the existing diet/coverage signals: composition vs DECLARED baselines,
    single-origin share (links substrate), wire-dependence share
    (lineage), echo share, collection-time regularity — descriptive,
    never auto-corrective, with one-click "broaden" suggestions from the
    catalog's under-represented regions.
A4. **Guided investigations as TEACHING recipes** *(S5/S2).* Narrated
    multi-step recipes chaining real tools ("Follow a story to its
    origin", "Watch one event through five countries", "Test a folk
    belief with FDR discipline" — the lunar framework as curriculum).
A5. **The Socratic empty state.** Wherever data cannot answer, say what
    WOULD be needed (sources, time, places) instead of showing thin
    results that invite over-reading; generalizes the power-style
    "what's missing" already queued for evidence-tiered cards.
A6. **Mention-context honesty** *(C5).* Slice 1: a stated lexical-limits
    caveat on keyword surfaces (cheap, ×12). Slice 2: negation-window and
    quoted-speech FLAGS on mentions (heuristic, per-language, labeled as
    heuristics; counts shown split). Research note filed for further.
A7. **The metadata-shadow line in consent popups** *(C6):* one sentence
    naming what the queried host could infer from the request pattern.
A8. **Saved analyses with corpus-state stamps** *(S3):* a re-runnable
    record (query, params, corpus passport at run time) — reproducibility
    for one's own past conclusions; pairs with the signed evidence path.
A9. **"What changed since I last looked"** *(S2 retention, honestly):* a
    since-last-visit diff of the corpus (new sources' first articles, new
    flagged edits, watch-rule hits when those land) — facts, not a feed
    of opinions.

*The full ACTION PLAN built from these features — step order, rationale
per decision, my commentary, acceptance criteria, dependencies — lives in
`docs/archive/releases/V01_ALPHA_ACTION_PLANS.md` (Plan A).*

---

## Elections & the civic vertical — evidence trails, never a verdict (maintainer concept 2026-06-15; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **Still designed-only** (verified: no elections module in `src/`). The 2026-07-14 coverage-floor and projected-date-honesty rulings in `CLAUDE.md` extend this section and are binding on whoever builds it.
>
> **AMENDED 2026-09-07 (PROMPT 23 rulings V1-2 / V1-3 / V1-8):** still designed-only for rosters and polls, but the calendar half now has code — see `src/civic/`. **V1-8: the sourced worldwide CALENDAR at the ruled coverage floor is the 1.0 bar; candidate rosters and the poll Tier-2 method audit are POST-1.0.** **V1-3 (exclude restrictive licences entirely) removes IFES ElectionGuide**, which the design named as the freshness half of the layered calendar — it is non-commercial and non-redistributable. The layering is therefore TWO sources, not three: the Wikidata CC0 snapshot + the hand-curated entries + the parallel networked session's sourced recurrence-rule research. **Snap elections are the stated, known gap in the 1.0 calendar** (ElectionGuide was the source that covered them), and the `projected` tier's "check the official source" caveat is what carries it honestly. **V1-2 (no user-supplied API keys) removes OpenFEC**, so US campaign finance is out of scope.

**The concept (maintainer):** make elections the flagship civic use case for the
everyday person — list upcoming election dates and campaign windows in the agenda,
and a LOCAL, LLM-LESS analytics layer (keyword + When×Where×Who + the corpora
flagship) to help a citizen detect trends and stories and broaden their OWN
perspective on a vote (candidates, candidate-corpora, framing). Audience-widening;
deeply on-mission (press-freedom, anti-single-origin, "History must not be silently
rewritten"). Builds almost entirely on EXISTING substrate (agenda dates, WWW
extraction, the corpora window, trends, links/lineage, source-competitive) — a
COMPOSITION plus a curated data layer, not a new engine.

**Three framing INVERSIONS (the honesty conditions; without them the feature
betrays the constitution):**
1. NOT "politically neutral" → **plural & transparent about its OWN bias.** The
   transversal audit §5 already ruled neutrality undefinable; never claim it. An
   election corpus inherits every known app bias (US-centric catalog, English-only
   VADER, robots-permissive survivorship, install-time recency) and in elections
   those can move votes. The banner is REPRESENTATION-against-declared-baselines —
   the "Your lens" dashboard (feature A3) applied to the election corpus — never
   "neutral". A tool that BELIEVES it is neutral stops disclosing: more dangerous
   than one that knows it is biased.
2. NOT "tell the user what's happening / their voting implications" → **evidence
   trails they navigate themselves** (the Claim Workspace, feature A1). The app is
   a lens, never a verdict, never voting advice. The LLM-less constraint is the
   ASSET: no generated synthesis = no smuggled slant; the user synthesizes, the
   app sources + does the math.
3. NOT "detect candidates / sentiment / momentum" → **curated sourced scaffolding
   + descriptive, caveated analytics.** NO horse-race number ever; NO auto-detected
   candidate lists; NO per-candidate sentiment verdict; NO poll-of-polls forecast.

**Mention-volume must be FOUGHT, not footnoted.** The analytics stack measures
coverage volume + keyword momentum; an everyday reader reads "Candidate X has 3× the
articles, rising" as "X is winning / better". That is popularity + recency bias
weaponised — in elections even correlation misleads (more coverage = more
controversy / media access / incumbency, not support). The honest line is **name the
shape, never prescribe it**: show the distribution + concentration (Gini/entropy),
single-origin-discounted, and explicitly DECLINE to divide by any "should" baseline,
because none is honest for candidate coverage (poll share is circular; last-vote
share bakes in incumbency; equal-time is the false-balance fallacy). Naming the
refusal IS the honesty, not an omission.

**Candidate rosters are CURATED, never deduced.** The entity extractor is lexical,
no disambiguation, "deduced, never confirmed" — auto-listing candidates would merge
same-names, surface pundits/family as candidates, over-rank the incumbent, hide
minor candidates; omitting or mis-ranking a candidate is itself a political act. The
roster is the SAME two-class model as the reader header: each candidate carries a
STATUS (presumed / declared / officially-nominated / withdrawn / disqualified) +
PROVENANCE (who says so, as of when, which source). Handles captured electoral
commissions (the state source is ONE claim among several, never ground truth) and
pre-nomination "presumed" runners (France 2027 today: zero officially nominated,
obvious presumed runners). Candidacy itself becomes evidence, not fact.

**The honest first slice (lowest risk, highest certainty, pure data):** a sourced
**elections calendar** in `configs/world_events.yml` — a new `elections` calendar,
`category: political`, `tags: [election, democracy, <ISO2>]`, each entry the
electoral-commission `official_url`, `confirmed: false` + a `note` for not-yet-fixed
exact dates (the summits pattern), movable-marked. Gives "France 2027 presidential —
campaign window open" in the agenda today, subscribable as a smart-calendar tag query
("all elections in Africa"), with zero fabrication. SCOPE DISCIPLINE: a wrong date
the user trusts is worse than no date — ship a sourced DATE calendar before
pretending to hold candidate registers for 190 countries; pilot ONE election
end-to-end (France 2027) before generalising, because the per-country
contested-source problem is exactly where honesty breaks.

**"Election-window integrity desk" (the 10th scenario card) — DROP the branding,
keep the capability.** "Integrity" presupposes integrity-to-measure and rings the
bell for fraud-narrative crowds; the same data (reports of irregularities,
single-origin-discounted, claims-as-claims) is SAFER served by the general
claim-provenance / single-origin tooling (the manipulation-pattern cards below)
applied to election claims, with NO special "integrity" label. The word is the
liability.

**The everyday-person PARADOX (recorded honestly):** the honest tool withholds the
simple confident answer ("who's winning") the everyday audience walks in for — it is
cognitively HEAVIER for exactly the audience the feature means to add. Resolution:
CHANGE THE PROMISE from "tells you who's winning" to "shows you how to read the
coverage yourself, and catches the manipulation aimed at you", delivered through the
guided Claim-Workspace layer + informed-consent-by-layering. If that guided layer is
not excellent the feature fails its own goal (the user reads the volume chart as a
scoreboard anyway). The UX is the ethical load-bearing wall, not polish.

---

## Poll analysis — the published questionnaire and its toplines, read directly (design note, 2026-12-18; RC12 = c places it in 0.8; ruled 2026-12-18, the first data row open)

> **Status: RULED 2026-12-18 (the coordinator, under the maintainer's autonomy grant of the same day; the note itself
> is the project register's R1086, and the ruling on its four points takes the register's next number, which Plan gives;
> neither is back-filled into `docs/ledger/RULINGS_INDEX.md` yet).** The ruling is written out at the end of this section.
> It opens the first data row with no fetch at all: an offline import of a small file of the app's own format and the
> structural flags (row 1166, slice S1). It rewrites the earlier section of 2026-06-15 («auditing METHOD,
> never adjudicating RESULTS»), which the maintainer said had not been properly interpreted (G6, 2026-09-15): «I
> initially wanted the app to ingest poll data information to allow users to see them and interpret them directly instead
> of hearing people talk and discuss about them. Let's empower users with raw poll results. Let them access to the poll's
> questions exact verbatim, let them detect questions that orient answers.» RC12 = c (2026-09-29) placed it in 0.8 with
> the maintainer's caution: «this needs a careful approach, as most polls data are, unless I'm mistaken, private or
> confidential». The earlier text (the four-tier method audit) is in git history; the rules of it that still hold are
> carried below. V1-8 keeps candidate rosters and the poll Tier-2 method audit post-1.0; this note is the raw-data half,
> which G6 and RC12 put first.

**What the user gets.** For one poll: who ran it and who paid for it, when and how it was fielded, the sample size, each
question **verbatim** in the order asked, the **answer options verbatim** in the order offered, and the **toplines** (the
published share choosing each option), all exactly as the publisher printed them, with the publisher's own link. The user
reads the poll itself instead of someone's account of it. The app adds nothing to the numbers: no average across polls,
no trend line through different pollsters, no forecast, no «who is ahead».

**What is in scope, and what never is.** The maintainer's caution is right: the respondent-level data of most polls (the
row per person) is private, licensed or confidential, and some toplines circulate only to the client. So:

- **In scope: what a publisher has itself made public** — a questionnaire and its topline results published on the
  pollster's, the sponsor's or a public body's own site (a PDF or a page), or required to be published by a code the
  pollster belongs to. Candidates to check when a data row opens (ruled 2026-12-18: Eurobarometer first, the others wait; see the ruling below) (written from memory, none verified here; each needs its
  rules and terms read first): members of the British Polling Council, whose rules are understood to ask for the full
  wording and tables of a poll made public; members of the AAPOR Transparency Initiative; public-body surveys such as the
  European Commission's Eurobarometer, whose questionnaires and results the Commission publishes; and national statistics
  offices' opinion surveys. **A host, its terms, its robots file and its licence are facts the data row brings before any network
  code, as the conflict lane is asked to bring for its UCDP download.**
- **Never in scope:** respondent-level microdata (even where it is downloadable after registration, as in archives such as
  GESIS or the Roper Center, whose access terms are described here from memory and not verified: an account and a licence
  per user is not "published"); anything behind a login, a paywall or a
  client relationship; crosstabs a publisher did not publish; leaked or forwarded documents; and any poll whose publisher
  forbids reuse. A poll known only from a news article is shown as the article's claim, with no questionnaire, never
  reconstructed.
- **Personal data: none.** A published topline is an aggregate; nothing about a respondent is ever stored. A field
  interviewer, a respondent quote or a named panel member, where a publication prints one, is not kept.

**How it arrives (a sketch for the data row to confirm, not a design decision; ruled 2026-12-18 to fixed file addresses with no listing, and no fetch is built yet: see the ruling below).** The same pattern as the other keyless
verticals: an operator-chosen list of publishers, one consented fetch per publisher behind the ONE consent popup
(invariant #14) and the kill switch, robots fail-closed, the document kept as fetched with its date and hash, and the
questions and toplines extracted from it **with the page or line each came from**, so a reader can check every extracted
number against the document in one click. Where extraction is not certain (a scanned PDF, a table split over pages), the
poll is kept as the document alone and says «questions not extracted», never a guess. A poll is an instance of the
official-statistics pattern: a pollster's series over time is its vintages, and comparisons across modes (phone, online,
face to face) are never made silently.

**The leading-question flags: the method.** G6 asks that users can «detect questions that orient answers». A flag points
at a feature of the text that survey methodology names as able to move answers; it never says the poll is biased, never
scores it, and always shows the exact words it points at with the principle it rests on. Two kinds, kept apart:

1. **Structural flags — counted, language-agnostic, always on.** Read from the answer options and the question's layout,
   not from the meaning of words:
   - *Unbalanced options:* more options on one side of a scale than the other (three favourable, one unfavourable), counted
     from the options the publisher printed.
   - *No middle option* on a scale that has sides, and *no «don't know» or «no opinion»* option: a forced choice. Shown as
     a fact; it is a design choice that can raise the share giving an opinion.
   - *Agree/disagree format:* a statement to agree or disagree with, which methodologists associate with acquiescence (a
     tendency to agree).
   - *Two questions in one:* a single question asking about two things joined by «and» or «or» in the stem, flagged only
     where the two objects are separate items in the question's own grammar; shown as «may be two questions», never as an
     error.
   - *Order:* the question's position after questions on the same subject (a context effect), shown as the questions
     that came before it, verbatim.
2. **Wording flags — per language, off where the language has none, and labelled as such.** A short published list per
   language of features the literature names: a premise stated as fact in the stem, an argument for one side given before
   the question with none for the other, a named authority or endorsement in the stem, emotionally loaded words from a
   cited list. Each flag carries the pattern, the cited source and the exact text. A language without a list shows «no
   wording check in this language», never silence (the per-language capability caveat).

Every flag cites its source in a bundled, dated list (for example Schuman & Presser, *Questions and Answers in Attitude
Surveys*, for the wording flags; the AAPOR and ESOMAR codes for the disclosure items), each entry with what it claims and its caveat. **The flags never combine into
one figure.**

**The rules carried from the earlier section, unchanged.**
- **No composite poll quality score** — flags and disclosures, never a number (CardSchemaError).
- **Opacity outranks disclosed imperfection.** A poll whose wording is published, even with a leading question, is more
  useful than one whose wording is hidden. The front of a poll's card says first what was NOT published (wording,
  options, sample size, field dates, sponsor), and only then the flags on what was.
- **Never label a poll useless, biased or push-polling.** The user reads the verbatim text and the flags, and concludes.
- **Toplines side by side, never averaged.** Two polls on one question are shown next to each other with their dates,
  modes and sample sizes; the app draws no line through them.

**What the ruling on this note had to settle before a data row opened.** (1) Whether the in-scope line above
is the right line (published by the publisher itself; nothing needing an account). (2) The first publishers to check, and
that each brings its host, terms, robots and licence first (the pattern asked of the UCDP download). (3) Whether the structural flags may ship
before any wording list exists (this note proposes yes: they need no language). (4) Where a poll shows: proposed beside the
elections in the Agenda tab (its Elections coverage view) and on the dossier's elections rail for a country, never
on Home as a Lead on its own.

**The ruling (the coordinator, 2026-12-18 20:59 and 21:01 UTC).**
1. *Scope: yes, as written.* Added: every poll shown carries its publisher, field dates, sample size and method as
   published, and says «not published» where one is missing, never a guess.
2. *Eurobarometer only, at first.* Before any network code, its exact host, terms, robots file and licence come to the
   coordinator, read from the live pages, or marked unverified where they could not be read. The same shape as the
   UCDP ruling: fixed file addresses written into the release, no listing or guessing, a consent naming the host and the
   size in 12 languages, refused in airplane mode, nothing from the library sent, an offline path for a file the person
   downloaded, and an additive table covered by backup, restore, wipe and export. Members of the British Polling Council
   wait for a separate ruling.
3. *Structural flags first: yes,* each showing the exact printed text and the principle it cites. No per-language wording
   list and no score in 0.8.
4. *Placement: yes.* The Agenda's elections view (its Elections coverage view) and a country dossier's elections rail only, never a Lead on Home.

With this, the first data row may open.

The second message set the first data row's limits. Build the structural flags and the offline import, and no egress
code. Do not write a reader for a file layout nobody here has seen: until a real published Eurobarometer «Volume A»
and its questionnaire have been read, the offline import takes a small documented format of the app's own (the questions,
the printed options in order, the published toplines, the publisher, the field dates, the sample size, the method, and the
source address as text), and a Eurobarometer-specific reader waits. A dropped file is untrusted input: its size is bounded,
any archive member and uncompressed size checked, no macro or external link followed, no formula evaluated.

*Where this stands (the lane's note, not the ruling's words):* the build sandbox could not reach europa.eu or
data.europa.eu, so every Eurobarometer host fact (host, terms, robots file, licence, file addresses) is unverified;
reading the robots file, the terms and the file addresses is on the maintainer's optional list and blocks nothing.
**No fetch is built.**

*How the first slice is to meet it (the lane's design, not the ruling's words; not yet on main):* the app's own format
is to be a small JSON file, read only when it is that, with a workbook, an archive or a PDF refused by its first bytes.
Its flags are to rest on what the file marks, because the app reads no words: which option is the middle of a scale, a
«don't know», or on which side of a scale (for *unbalanced options*, *no middle option* and *no «don't know»*); whether
a question is an agree/disagree statement (a per-question format mark); and which questions share a subject (a
per-question topic mark, for *order*). Each flag is to say that it rests on the file's marks. So for 0.8 the structural
flag above that needs the words themselves («two questions in one») waits, the wording flags wait (ruling point 3), the publishers named in
the scope list other than Eurobarometer wait (point 2), and the consented fetch sketched under «How it arrives» stays
unbuilt.

---

## Manipulation-pattern card models — detect STRUCTURE, never deception (maintainer ask 2026-06-15; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **MOSTLY SHIPPED — 6 of the 9 card models exist as producers.** `src/analytics/`: `laundering.py` (#6), `recycled_claim.py` (#1), `headline_body.py` (#7), `emergence.py` (#3), `concentration.py` (`find_flooded_topics`, the flood half of #4) and `copypasta.py`. Genuinely open: the BURY half of #4 (needs a real external trigger), event-timed-op (needs the elections roster) and outrage-intensity (secondary by design — it annotates another card, never a standalone Lead).
>
> **CORRECTED 2026-09-07 (PROMPT 23 staleness guard, tree-anchored `main` @ 965e3e54) — the banner directly above was WRONG about two of its three "genuinely open" items, and is kept rather than rewritten because a status line that was wrong is itself the finding. It is 8 of 9, not 6.**
> **The BURY half of #4 SHIPS:** `buried_topic` (`src/briefing/producers.py`), `find_buried_topics` + `BURY_CAVEAT` (`src/analytics/concentration.py`), registered in `_PRODUCERS`, catalogued in `src/briefing/catalog.py`, exploration surface in `src/api/signals.py` — landed in **PR #568** (merge `1287630f`), i.e. it had been in the tree for over two months when the banner above was written. The "needs a real external trigger" blocker was resolved by a substitution this section did not anticipate: **the rest of the corpus IS the trigger** — a two-proportion z-test of the source's topic share against the rest-of-corpus share, BH-FDR corrected across the (source, topic) family, with specialization (a different beat, region or language) stated as the innocent explanation. Amend §4's "alongside a real external trigger" accordingly.
> **Outrage-intensity (#8) SHIPS too:** `src/analytics/outrage.py`, wired as an annotation inside `src/analytics/headline_body.py` and never a standalone Lead — which IS #8's own spec above ("SECONDARY — annotates, never fires alone"). Listing it as open confused *secondary by design* with *not built*.
> **Genuinely open: #9 alone** (event-timed operation), and per the 2026-09-07 V1-8 ruling — elections ships its CALENDAR at 1.0, rosters post-1.0 — it is now blocked past 1.0 by ruling rather than by neglect, since #9 composes #3 + #6 + the agenda candidate roster.

**The necessary reframe** (the literal premise "autonomously detect disinformation"
is both impossible and unethical): you cannot detect manipulation/deception with
keywords + sentiment — nor reliably with frontier AI — because it is a claim about
INTENT + TRUTH, which are not in the text; any tool that LABELS content
"disinformation" is a censorship engine that floods false positives (satire,
advocacy, honest-but-emotional reporting) while missing every well-written lie. So
the app NEVER detects deception. It detects STRUCTURE and PROPAGATION — observable,
countable, reproducible facts about how content is shaped and how it moves — and
shows them; the user supplies the interpretation. This single shift delivers three
requirements at once:
- **It is why this can be AI-FREE, and AI-free is the ETHICAL ASSET here:**
  structural signals are fully explainable/auditable; an AI detector is a black box
  encoding its trainers' bias. A centralised AI disinformation-detector is itself one
  of the "superpowers" to fear (a single point deciding truth for everyone,
  capturable). The local / transparent / reproducible / verdict-incapable
  architecture IS the ethical answer to that threat.
- **It is where NEUTRALITY actually comes from:** structural signals are politically
  INVARIANT by construction (a double-barrelled question is double-barrelled whoever
  wrote it; near-identical text from a hidden common origin is that regardless of
  side). Forbid any detector that keys on a TOPIC or viewpoint word. SELF-AUDIT the
  flag distribution (does it disproportionately fire on one country/language/side? =
  a hidden detector bias) like the catalog-bias self-audit — neutrality MEASURED, not
  asserted.
- **A description cannot be a false accusation:** "47 sources, near-identical text,
  common origin not disclosed, within 12 min" is simply true.

Sentiment is the JUNIOR partner: English-only VADER, no negation/sarcasm → never a
primary flag, only baseline-relative + secondary, useless outside English until
per-language lexicons exist. Keywords + structure carry the load.

**THE SHARED SPINE** (all nine cards reuse four statistics — few primitives =
auditable, itself an FP/FN defence):
1. **Effective independent origins `r`, never the article count `n`** (the maths
   heart of the anti-false-triangulation ruling). Over a cluster's duplication +
   citation graph, `r` = articles NOT reducible to the dominant origin (graph roots
   with in-cluster in-degree 0, counted by distinct source). Corroboration strength =
   `r`; the honest headline is "n=15 reports, r=1 origin". Cheap approximation
   `r ≈ s·(1−ρ)` (s distinct sources, ρ single-origin share); exact from `lineage.py`.
2. **Benjamini–Hochberg FDR control across the daily scan** (the load-bearing FP
   defence at scale). Thousands of clusters/terms/phrases per day ⇒ the look-elsewhere
   effect fires spurious hits at any fixed threshold; rank the day's candidate
   p-values, apply BH at a stated q, surface only survivors, print "1 of N candidates
   scanned".
3. **Surprise vs the CORPUS'S OWN baseline — a tail probability or z-score, never an
   absolute threshold** (the only honest baseline a local-first app has). Poisson
   upper tail `P(X≥k | μ=λw)` for bursts; z for shares/sentiment; surprisal bits for
   phrase rarity; wrap proportions in `proportion_ci_wilson` so small-n degrades
   loudly.
4. **Convergence is a logical GATE (AND of independent tests), not a multiplied
   probability** (the signals correlate; multiplying p-values fabricates precision).
   Require each independent test to clear its threshold; report the COMPONENTS, never
   a joint "probability of manipulation" — the no-score rule enforced by maths.

**THE NINE CARDS** (each: statistic → fires-when gate → `signal` components (no blend
→ passes `assert_no_score_fields`) → bucket → caveat naming the innocent twin). New
PRODUCERS feeding EXISTING buckets, not a new subsystem.
1. **Manufactured consensus / astroturf** → `overtold`. MinHash/Jaccard cluster
   (θ≥0.8) + Poisson burst surprise of k near-identical pieces in window w vs topic
   rate λ + single-origin share ρ→r. Fires: k≥k_min ∧ w≤w_max ∧ r≤r_max ∧
   origin ∉ disclosed-wire whitelist (BH-survived). signal{sources s, window_min w,
   independent_origins r, jaccard θ}. Caveat: undeclared wire / shared press release.
2. **Talking-point distribution (copypasta)** → `overtold`. Phrase surprisal
   I(g)=−log₂P(g) from corpus k-gram freq (k=6–10), m distinct non-syndicated
   sources, EXCLUDING quoted-attributed spans. Fires: I(g)≥τ ∧ m≥m_min.
   signal{phrase_len k, sources m, surprisal_bits I}. Caveat: shared unquoted
   statement / stock phrase; rarity from your corpus only.
3. **Manufactured emergence (zero-to-everywhere)** → `rising` (recipe →
   `investigate`). Born-wide ratio β=day1_sources/peak_sources, pre-onset 30-day
   baseline≈0, anchoring-event check vs the WWW substrate. Fires: prior_30d≈0 ∧
   β≥β_min ∧ no datable primary anchor. signal{first_day_sources a, peak_sources b,
   breadth_ratio β, prior_30d 0}. Caveat: viral events also spike; a missing anchor
   may = we didn't ingest it (FN honesty).
4. **Flood / bury** → `overtold` / `undertold`. Flood: topic-share
   z=(p_now−μ_p)/σ_p vs the source's OWN history (`concentration.py`). Bury: coverage
   breadth = covering/active sources alongside a real external trigger. Fires: flood
   z≥z_min; bury breadth≤b_min ∧ trigger. signal{share_zscore z, share_now p,
   baseline μ}. Caveat: volume ≠ importance; big stories legitimately dominate.
5. **Recycled / zombie claim** → `watch`. Temporal displacement
   Δ=D_pub−median(mentioned_dates) (`dateextract.py`), tightness via IQR, optional
   near-dup match >Δ months old. Fires: Δ≥T_months ∧ tight cluster.
   signal{displacement_months Δ, mentioned_median d, published_at D_pub}. Caveat:
   normal for retrospectives/anniversaries; flags age, not intent.
6. **Source laundering / citogenesis** → `investigate` (FLAGSHIP — purest structure,
   zero language dependence). Directed citation graph; independent origins r =
   distinct-source roots; cycle detection (DFS) for news↔wiki loops. Fires: r=1
   (single root) ∨ cycle present, n≥n_min. signal{articles n, independent_origins r,
   cycle_present bool}. Caveat: single-origin is common for genuine scoops; it means
   corroboration is weaker than the count, not that the claim is false.
7. **Headline–body mismatch (clickbait)** → `debunk`. Lexical divergence
   d_lex=1−|H∩B_top|/|H|; sentiment gap Δs=|sent(H)−sent(B)| (English only). Fires:
   d_lex≥d_min ∨ Δs≥g. signal{lexical_div d_lex, sentiment_gap Δs, lang}. Caveat:
   summarising/metaphorical headlines do this innocently; sentiment English-only.
8. **Outrage intensity (sentiment anomaly)** → `investigate` (SECONDARY — annotates,
   never fires alone). Baseline-relative z=(|sent|−μ_{|sent|,T})/σ_{|sent|,T} vs the
   corpus's absolute-valence distribution for topic T; per-source volatility. Fires:
   z≥z_min, English only, AND only attached to another card. signal{sentiment_zscore
   z, lang en}. Caveat: atrocity reporting is also charged; emotion ≠ manipulation;
   meaningless outside English.
9. **Event-timed operation (October surprise)** → `watch` (COMPOSITION of #3+#6+the
   agenda). Proximity E−O days (election date E, term onset O) gated by emergence
   (#3) ∧ single-origin (#6) ∧ entity ∈ the agenda candidate roster. Fires:
   O∈[E−d,E] ∧ #3 ∧ #6 ∧ agenda actor. signal{days_before_event E−O, breadth_ratio β,
   independent_origins r}. Caveat: real late news exists; timing alone means nothing.

**FALSE-POSITIVE / FALSE-NEGATIVE DISCIPLINE (what "ethically impeccable" means as a
spec):**
- ASYMMETRIC by design + STATED: a false positive here is a defamation that detonates
  neutrality; a false negative leaves the user where they started ⇒ the SURFACING is
  precision-biased (when in doubt, stay silent).
- Recall is not sacrificed, it is RELOCATED: separate what the app PROACTIVELY
  surfaces (high bar — the convergence gate) from what it lets you EXPLORE (full
  recall — every similarity score, timestamp, graph drillable). High bar to push at
  you; zero bar to go look.
- No single-signal cards (the gate). Always show the base rate / denominator. Show
  the INNOCENT EXPLANATION next to the pattern (state the null hypothesis; never
  collapse to one reading). Reproducible-or-it-doesn't-ship (exact
  articles/phrases/timestamps/edges shown). Target-blind + self-audited flag
  distribution. n + caveats, never a probability (no "87% fake").

**THE HONEST CEILING (state it as loudly as any flag):** a single well-written lie is
invisible (no structural anomaly); the detectors are EVADABLE and the adversary
adapts (vary phrasing beats near-dup, stagger timing beats bursts, fake origins beat
single-origin) ⇒ print "the absence of a flag is not the absence of manipulation" on
every producer; the language gap concentrates misses exactly where the app claims
most coverage (sentiment English-only; CJK keyword extraction nonfunctional) ⇒
disclose detector capability PER LANGUAGE (the audit §5/§6 honesty matrix). This is a
manipulation-pattern MICROSCOPE (makes structure visible/explorable), never a
DETECTOR (never certifies is/isn't manipulation).

**BUILD ORDER:** card #6 (citation graph) + #1 (near-dup cluster) FIRST — purest,
most language-agnostic, highest-signal, primitives already in `src/signals/`
(`lineage.py`, `near_dup.py`, `concentration.py`); the rest are increments on the same
four statistics.

**OPEN QUESTIONS (parked, maintainer "not sure" 2026-06-15):** (a) how hard to lean
on Tier 4 / the journalist-facing lens; (b) whether to ever use the words "push poll"
or only describe the mechanic ("this item embeds a negative claim inside the
question"); (c) whether the everyday-person promise should answer "who's winning"
more directly than the evidence-trail-only stance.

## LLM-assisted PERCEPTION — who/where/who extraction, sentiment, and an eval harness (maintainer brainstorm 2026-06-18; EVALUATION — reconciliation pending the maintainer's PARALLEL internet research)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED, eval-gated as this section demanded.** `src/ai_layer/perception.py` is the harness and `perception_extract.py` the extraction, writing ONLY `ai_keyword` candidates under `ai-who` / `ai-place` / `ai-date` — never the trusted index. A language or field that fails the hallucination floor is honestly gated rather than attempted; the never-evaluated case refuses too.

A long evaluative session on where small LOCAL models genuinely help. The maintainer is
running a parallel research pass with full internet access; this records what we
CONVERGED on and what stays OPEN so context-summarization can't lose it. Builds on the
AI-layer (the `src/ai_layer` logic #330/#332). **STORAGE UPDATED 2026-06-18 (see CLAUDE.md
(3) — REVERSES the 2026-06-17 strict-physical-separation ruling):** AI-derived analytics now
live in their OWN tables in the MAIN DB (`ai_keyword`, FK to articles, rendered inline labelled
"AI-derived · unreliable"), for UI integration + fast corpus-wide selection; integrity preserved
by construction (own table + no score + provenance + an invariant test that the trusted index
never reads it). The separate `ai_layer.db` was migrated away. NOT approved-to-build except the
who/where/when SCOPE ruling + the eval-first methodology below.

**THE DOCTRINE (the organizing line that answers every sub-idea):**
- LLMs are strong at **PERCEPTION** (extract, disambiguate, compress, translate, resolve
  coreference) and weak/dangerous at **JUDGMENT** (grade, rank, decide truth or worth).
- Sharper axis: prefer tasks whose every output is **locally checkable** (read the snippet,
  verify the date/place in seconds) and **validatable** (ground truth exists), stored as
  confirmable **CANDIDATES** in the AI layer — never trusted fact, never a quality/selection
  gate.
- **Small-local-model reality:** "LLMs are good at X" is calibrated to frontier models; the
  1–3B (and ~30B-on-CPU) models this project runs are weaker (more hallucination, shakier
  schema adherence). So NOTHING is assumed — everything is MEASURED on the shipped model.
  Models improve fast ⇒ the eval harness is a reusable, model-independent regression tool
  (build the labeled set once, re-run per model, watch the curve).

**AGREED — LLM who/where/when extraction (the strongest, most-defensible application):**
- **SCOPE (maintainer-ruled 2026-06-18):** dates, places, and **WHO = persons AND
  organizations/entities** ("the Department of Justice is a who"). Explicitly **NO "what" /
  events** — events have fuzzy ground truth (low human inter-annotator agreement) and the
  biggest hallucination surface, so they're dropped. Matches the existing
  `article_entities` person/org classes + `who_aggregate`.
- **Why it's the best LLM fit:** validatable (dates/places/who have ground truth); LLMs
  genuinely beat the rule-based extractors at disambiguation (Paris TX vs FR), coreference
  ("the president" → who), relative dates ("next Tuesday"), org surface-forms
  (DOJ = Justice Department), and multilingual text; and it slots into the two-class
  deduced/confirmed model + the AI layer + the temporal map.
- **Implementation shape (AFTER the eval validates a model):** an AI-LAYER batch job
  (reusing the #330/#332 store) producing confirmable candidates (date / place / who) each
  with a source snippet + model provenance; surfaced as a DISTINCT, toggleable layer on the
  temporal map + reader, BESIDE (never overwriting) the rule-based trusted When×Where×Who;
  coordinates resolved by the GAZETTEER (the LLM proposes the place STRING; never let it
  fabricate lat/lon precision); PER-LANGUAGE gating; loopback Ollama (airplane refuses).

**AGREED — the EVAL-FIRST methodology (the falsifiable test, before any implementation):**
- ONE task-pluggable eval harness: a labeled corpus + a scorer comparing a CANDIDATE (LLM)
  against the rule-based BASELINE, per stratum. Lives in eval tooling, touches NO trusted
  data; the maintainer runs it on their machine (has Ollama) and sends the report (the
  established "run it, send the log" loop).
- **Dataset = (A) a synthetic, DIFFICULTY-TIERED (1–5), PHENOMENON-TAGGED set across all 12
  UI languages** — the explicit tiering/tagging is what makes a synthetic set RIGOROUS
  (the author's hand is auditable, not hidden). Probes: relative dates, ambiguous places
  (Paris TX/FR), ambiguous persons (Washington person/place), org surface-forms + aliases,
  **metonymy** (Beijing / the White House / the Kremlin as actors-expressed-as-places — TAG
  and MEASURE how the model reads them, never force one answer), coreference, negation,
  non-gazetteer Global-South places, non-Latin numerals. Gold for ar/zh/ja/hi/bn is flagged
  `needs-native` (an eval with wrong gold measures nothing) and scored as its own stratum.
  **PLUS (B) a smaller HAND-LABELED REAL-article set** for external validity — the synthetic
  set measures CAPABILITY, not the real-world hit-rate.
- **Scoring:** precision AND recall AND **hallucination rate** (exhaustive gold ⇒ any extra
  emission = a false positive — this is what catches the failure mode that matters); broken
  out **per language / tier / phenomenon** (the bias IS the result, never the average); WHO
  scored with its **person/org class**; deterministic run (temperature 0 / pinned
  model+quant+prompt); the LLM place-STRING extraction scored SEPARATELY from the gazetteer
  COORDINATE resolution.
- **The de-US-centring guard, baked into the test:** LLM + gazetteer coverage is better for
  Western/English/well-documented places, so a naïve enriched map goes DENSER over the West
  (a cartographic lie that implies "more happens in rich countries"). The eval measures
  per-stratum P/R AND error STRUCTURE (systematic vs random) so the bias surfaces as a
  number; the implementation then gates by validated language and reports coverage gaps
  honestly, rather than emitting confident pins it can't justify.

**OPEN (still evaluating — NOT approved):**
- **LLM-as-GRADER** (a reliability/quality grade in metadata to qualify/disqualify
  articles): leaning AGAINST a composite grade — it breaks no-composite-scores,
  LLM-less-as-asset, reproducibility, de-US-centring, and the anti-censorship stance;
  documented LLM-judge **verbosity bias would REWARD the very padding the maintainer
  hates**; and "reliability" is unvalidatable (no ground truth). Salvageable kernel = a
  DESCRIPTIVE, decomposed **"substance / did-this-waste-my-time" lens** (intra-article
  density, headline-body match, attribution density), several dimensions RULE-BASED
  (reproducible), the LLM only for padding/density AS DESCRIPTION, AI-layer, never a gate.
  Plus a reproducible, LLM-FREE **source-behaviour profile** (recycled-claim rate,
  attribution density, original-reporting share) as the honest answer to "some sources are
  more worthwhile."
- **FACT-extraction → shortest SVO → novelty-by-aggregation:** SVO-string aggregation
  REJECTED — open-vocabulary canonicalization produces FALSE novelty (one fact, four
  triples), and the compression drops attribution/modality/negation (turning a claim into a
  "fact" = a falsification). Honest path = extract **ATTRIBUTED claims** (keep
  modality/attribution) + cluster by sentence **EMBEDDINGS** (deterministic) for SEMANTIC
  novelty, in the AI layer — BUT embeddings mishandle NEGATION ("X will run" vs "X will not
  run" cluster together), so polarity must be carried explicitly; and any corpus-novelty
  count must inherit the distinct-SOURCES independence discipline (anti-false-triangulation).
  The tractable, valuable part is the INTRA-article "core claim vs padding" signal, not
  corpus-wide novelty (which near-dup + entity/keyword overlap already partly cover, lexically).
- **SENTIMENT (replace the English-only VADER):** see the deep-research findings below.
  Leaning: an **XLM-R-based, MIT/Apache, ONNX-safe 3-class classifier** (deploy ONNX+INT8,
  torch only at build time), **per-language gated** (emit only for validated languages;
  caveat Hindi; withhold zh/ja/bn/nl/ru until validated — emitting a confident label from an
  unvalidated language is fabricated precision), **validated on NEWS** (MAD-TSC), a
  descriptive AI-layer lens never a gate — OR pivot the target to **SUBJECTIVITY /
  LOADED-LANGUAGE** (news-native, feeds the manipulation-pattern cards, "name the shape, not
  the verdict"), which several found a better fit than valence for news.

**DEEP-RESEARCH FINDINGS — sentiment / subjectivity classifiers (2026-06-18; live search
pass; flags: ✅ fetch-verified · ⚠️ search-derived from a named primary source, digits
unconfirmed · ❓ unverified/discard). The session BLOCKED direct fetches of huggingface.co /
arxiv.org / ACL (HTTP 403), so most numbers are the search index's rendering of those
pages, not raw reads — pin the ⚠️/❓ ones on a network where HF is allowlisted.**

Three load-bearing findings:
1. **News sentiment is intrinsically hard — it's the TARGET, not the model.** Journalists
   write to be objective, so sentiment is implicit, and you must separate "bad news" from
   "negative sentiment toward a target" (NewsMTSC EACL 2021; Balahur LREC 2010 ⚠️). Human
   inter-annotator agreement started <50%, reaching ~81% only after tightly constraining the
   task (⚠️). There is **no widely-adopted off-the-shelf MULTILINGUAL NEWS-domain sentiment
   model** with strong metrics; the multilingual-news DATA to fine-tune on is **MAD-TSC**
   (8 aligned languages, target-based, ACL 2023).
2. **Per-language quality is structurally uneven (UMSAB, macro-F1, ✅ fetch-verified from
   cardiffnlp/xlm-t):** ar 66.9 · en 70.6 · fr 71.2 · de 77.3 · **hi 56.4** · it 69.1 ·
   pt 75.4 · es 67.9 (avg 69.4). European ~67–77; Arabic mid; **Hindi a steep drop**
   (baseline as low as 36.6); and **zh, ja, bn, nl, ru are NOT in UMSAB at all** — 5+ of the
   12 UI languages have no sentiment-benchmark backing, and non-Latin transfer degrades hard
   (XTREME POS: Spanish 86.9 vs Japanese 49.2 ⚠️). A naïve multilingual deploy would
   re-create the de-US-centring harm (confident European labels, garbage/none for the Global
   South / CJK).
3. **ONNX/offline path: clean for XLM-R/DistilBERT, BROKEN for mDeBERTa, UNKNOWN for
   ModernBERT/mmBERT.** ✅ Optimum issue #2075: mDeBERTa-v3 exports to ONNX incorrectly
   (disentangled attention traces wrong → "always predicts the same label") — so the
   news-native subjectivity model (GroNLP, mDeBERTa-v3) needs a torch runtime or parity
   validation. Torch-free runtime IS achievable (export on a build box; ship
   onnxruntime + tokenizers + .onnx). INT8 ≈1.6–4× smaller, ~0.2–0.5 F1 drop — but the
   speedup needs a CPU with VNNI/AVX2 (on a 2-core VM INT8 can be SLOWER — verify), and
   quantization regressed in onnxruntime ≥1.21 (pin 1.20.1 or confirm the file shrinks).

Valence-sentiment candidates: **cardiffnlp/twitter-xlm-roberta-base-sentiment(-multilingual)**
(~278M, **MIT** ✅, 8 trained langs, tweets, 3-class, ONNX-safe — best-documented/peer-reviewed
XLM-T); **clapAI family** (Apache-2.0 ⚠️, 16+ langs, 3-class; `mmBERT-small` F1 82.2@140M ⚠️
but ModernBERT/mmBERT ONNX support ❓ — prefer clapAI's XLM-R-base variant for ONNX safety);
**lxyuan/distilbert-…-sentiments-student** (~135M, Apache ⚠️, distilled, no benchmark);
**tabularisai/multilingual-sentiment-analysis** (~135M, Apache ⚠️, 22 langs, **synthetic
LLM-generated training data**, 5-class); **nlptown/bert-base-multilingual-uncased-sentiment**
(**no declared license** ❌, 1–5 star — set aside). Alternatives (news-native): **subjectivity**
`GroNLP/mdebertav3-subjectivity-multilingual` (SUBJ/OBJ on news, CLEF-2023 2nd; mDeBERTa →
ONNX-risk; license ❓); **loaded-language** `kinit/semeval2023-task3-persuasion-techniques`
(XLM-R-large, 23 techniques incl. "Loaded Language"/"Appeal to Fear", news-trained; ~550M,
raw `.pth`, license ❓ — maps onto the manipulation-pattern cards); **emotion** XLM-EMO
(19 langs, 4-class, F1 0.85 ⚠️, MIT code, tweet-domain) or tabularisai-emotion (23 langs,
11 multi-label, synthetic). Sources: cardiffnlp/xlm-t (github.com/cardiffnlp/xlm-t; XLM-T
LREC 2022, arxiv 2104.12250); MAD-TSC (aclanthology.org/2023.acl-long.461, github.com/
EvanDufraisse/MAD_TSC); NewsMTSC (aclanthology.org/2021.eacl-main.142); AfriSenti
(github.com/afrisenti-semeval/afrisent-semeval-2023); XTREME (arxiv 2003.11080); Optimum
ONNX bug (github.com/huggingface/optimum/issues/2075); onnxruntime quantization
(onnxruntime.ai/docs/performance/model-optimizations/quantization.html); GroNLP subjectivity
(huggingface.co/GroNLP/mdebertav3-subjectivity-multilingual); kinit persuasion
(huggingface.co/kinit/semeval2023-task3-persuasion-techniques).

**RECONCILIATION:** the maintainer's parallel internet research (2026-06-18) reconciles
against this and pins the ⚠️/❓ figures before any build. The eval harness is the empirical
decider for BOTH who/where/when and sentiment (candidate vs baseline/VADER, per stratum, on
news). Approved-to-build so far = the who/where/when SCOPE (date/place/who incl. orgs, no
"what") + the eval-first methodology; everything else stays OPEN.

**RESEARCH RECONCILED + the CASCADE design (maintainer's parallel research, 2026-06-18):** the
maintainer's internet research INDEPENDENTLY arrived at the eval-first conclusion (no external
study ranks the models on our task; build a small stratified hand-labeled eval, Macro-F1 +
per-language confusion matrix, temp 0). It SHARPENS three points: (a) LLMs are good at COARSE
sentiment, WEAK on fine-grained/aspect/entity-level — so entity-directed sentiment is the
HARDEST tier (Zhang et al. 2023); (b) NEUTRAL is the consistent failure mode, and news is a
neutral register → expect over-calling; (c) Mistral + FINE-TUNING is the lever (Mistral-8B top
in a Feb-2026 disaster-sentiment study; a fine-tuned Mistral-7B beating GPT-4 in a defense-intel
multilingual task). **THE CASCADE (maintainer proposal):** prompt 1 = who/where/when → JSON →
stored as confirmable candidates with provenance (SECONDARY); prompt 2 = "how is each WHO
perceived" → TERTIARY, explicitly unreliable. Article-level sentiment judged USELESS (agreed);
entity-directed perception is the investigative target. MY REFINEMENTS (proposed, pending the
maintainer's nod): (1) NO numeric scale → a DESCRIPTIVE label (favourable/unfavourable/neutral/
mixed) + the EVIDENCE SPAN (locally checkable, avoids false-precision aura); (2) default HARD to
neutral/abstain (the news-neutral failure mode); (3) separate "bad news ABOUT X" from "negative
TOWARD X" (Balahur's subtask — measure portrayal, not event valence); (4) an exploratory
COMPARISON lens (feeds source-competitive analysis: "how does source A vs B portray X"), NEVER an
automatic selection filter (an unreliable signal must not silently shape the corpus). Maps to the
eval harness as TWO tasks: task 1 who/where/when (validatable); task 2 entity-perception
(neutral-heavy labeled set, scored only on entities task 1 got right, Macro-F1 + per-language
confusion matrix). All in the `ai_keyword`-style main-DB AI tables (per the storage update above),
tertiary tier, labelled "AI-derived · unreliable".

---

## Statistical-data ingestion + diversified honest visualization (maintainer-directed research 2026-06-25; designed-only)

> **Cross-reference (2026-09-07):** the NEWER (2026-06-25) statistics section; *"Worldwide official-statistics ingestion"* (2026-06-12) above is its precursor and holds the original rulings.

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **PARTLY SHIPPED.** The ingestion half is in `src/stats/`; the `ooviz.js` primitives are in the tree AND wired (22 `ooViz.` call sites — the audit that reported zero was searching the wrong casing). The honest-gaps rendering, the sparse-bar rule and the chart-decision framework's REJECT list are live conventions now, not proposals.

**Origin.** A maintainer-directed research push (2026-06-25) ran several internet-connected
sessions and folded their outputs in here. It started from "how reliable is TimesFM, and what
equivalents exist," widened to "extend our sources to pure government statistical data — we need
strong, *diversified* data-visualization," and to "broaden source diversity." The verbatim
session outputs are committed under [`docs/research/`](research/README.md) (statistics catalogues,
the chart framework + working primitives, the news-diversity catalogue) and are LEADS TO CONFIRM,
not facts to wire blindly (verify-before-trust; this project has been burned by fabricated
endpoints before). This section is the design record; it EXTENDS "Worldwide official-statistics
ingestion" (above) and "De-US-centring — the remainder," and reuses the markets chart toolkit,
`StatFigure`/`src.stats` (shipped since the 2026-06-12 design), `ooChart`/`ooMap`/`ooSubtabs`, and
the no-torch-in-core / local-first non-negotiables.

**BUILD STATUS — most of this is now SHIPPED (autonomous batch, 2026-06-25; merged to `0.09`).**
The design below is largely realized. What landed this session (per-slice detail in the CLAUDE.md
shipped-log):
- **Parsers (Phase A-CSV + E):** `parse_csv` (OWID tidy/long), `parse_jsonstat` (JSON-stat v2/v1),
  and bulk `parse_csv_wide` + `zip_csv_members`/`read_zip_member` (V-Dem/UCDP) — all pure, offline,
  gap→`None` never a fabricated 0, comparability only-when-stated, no score.
- **Viz adapter + honest chart (Phase B1/B2/B3):** `series.to_chart_series` (period parsing,
  comparability SEGMENTATION, gaps kept) → `ooViz.statSeriesPaths`/`statChartGeometry` (one subpath
  per comparability segment, a break never joined) → the Settings → Statistics time-series chart
  (`renderStatChart`, role=img + sr-table + visible caveat).
- **Choropleth (Phase C1/C2):** `ooViz.choroplethData` (the comparability GATE — incomparable basis →
  no-data, never recoloured) + `symbolRadii` (levels → area-honest proportional symbols) → the
  `store.map_figures` feed (`iso2` bridge, `multi_producer` flag, never averaged) + `/api/stats/map`
  → the ooMap stats layer (`renderStatMap`) in Settings → Statistics.
- **Live fetch clients:** `fetch_owid` (OWID CSV) + `fetch_jsonstat` (Eurostat/IRENA/PxWeb) — guarded
  factory, kill-switch refusal up front, caller-supplied URL verbatim (never a fabricated endpoint),
  wired into `POST /api/stats/figures/fetch` (`source: owid|jsonstat`). So there are now THREE live
  ingestion paths (WB/Eurostat SDMX-JSON · OWID CSV · JSON-stat).
- **The on-mission kernel — the revision-anomaly detector — SHIPPED:** `stats/revision.py`
  (`find_revision_anomalies`, retrospective-only, robust-z over a figure's OWN vintage history,
  model-free, no score, innocent-twin caveat) + `store.revision_anomalies` + `/api/stats/
  revision-anomalies` + the Settings → Statistics "Revision anomalies" UI.

**Open decisions 1–5 are now RESOLVED BY BUILDING** (the maintainer's "make all decisions"): (1)
forecasting = **retrospective-only**, implemented (no band crosses the last observation); (2)
classical-first, FM-not-built (the kernel is model-free); (3) sensitivity wording = neutral /
innocent-explanation-first, implemented in the revision UI copy; (4) CSV + JSON-stat parsers =
built; (5) choropleth normalized-only / levels→symbols = built (enforced in `choroplethData`).
**Still open:** (6) a `global`/`transnational` region value in the source schema (news-diversity
thread, not built); (7) key-gated stat sources (EIA/FRED/Comtrade) — deferred this cycle.

**REMAINING (not built this session):** curated `configs/stat_indicators.yml` (A1 — the Governments
tab's `src/stats/indicators.py` is a partial WB catalog) + a verified OWID-slug / JSON-stat-URL
catalog (needs a networked box — 403 here; never a fabricated endpoint); `parse_sdmx_json`
live-verification + Pacific/ECB wiring (A3, network); **Phase D diversified techniques** (small
multiples · dot plot · dumbbell/slope · association scatter — the `ooViz` primitives `binCounts1D`/
`bin2D`/`fiveNumberSummary` exist but are not yet wired to a surface); owid/jsonstat subscription
auto-refresh; true proportional-symbol *rendering* for level choropleths (the data layer refuses +
ranks; symbols need centroids); keying the Statistics-panel strings ×12.

### 1. Time-series foundation models (TimesFM & peers) — reliability + the ethical reframe

**Reliability verdict** (full report: `docs/research/statistics/timesfm_reliability_report.md`).
TimesFM-2.5 (Google, decoder-only patched, 200M, 16k ctx, Apache-2.0) is a strong-but-no-longer-
leading zero-shot forecaster on the contamination-resistant **GIFT-Eval** board (≈32nd avg MASE
rank as of mid-2026), behind **Toto-2.0** (Datadog) and **Chronos-2** (Amazon), both Apache-2.0.
Train/test **leakage** is the field's biggest reliability problem (Monash/ETT numbers are
discounted; TimesFM's GIFT-Eval result is comparatively clean because it trains on
GIFT-Eval-Pretrain). Class-wide: foundation models beat a decent **seasonal-naive baseline by
only ~⅓ on average**, are weak on short histories and long horizons, and interval calibration
degrades with horizon.

**Two hard walls** decide how (if at all) this fits: (a) the project's **no price-prediction /
no forecast-momentum** non-negotiable, and the LLM doctrine "perception, never judgment"; (b)
**no torch/onnx/transformers in core** — every model in the report needs PyTorch, so any FM is an
optional **external Ollama-style process over loopback**, never a core dependency.

**The reframe (RECOMMENDED): expectation / anomaly, never forecast; retrospective-only.** Don't
ask "what's next." Ask "given this history, what would a generic model have *expected* for the
period we already observed, and how far off was reality?" The user-facing object is the **residual
/ quantile position of an already-observed point**, with a hard rule: **the band stops at the last
observation** (no curve into the future, ever). That turns prediction (judgment) into anomaly
characterization (perception), matching the existing "surprise vs the corpus's own baseline" spine.

**Classical-first; FM probably not worth it for this domain.** Most official series are
annual/short → seasonal-naive / STL / ETS win and are lighter, reproducible, torch-free. So the
honest first build uses **no foundation model**; an FM is at most an optional far-future Tier B for
the few long seasonal series, and the UI would *show* whether it beat the classical baseline.

**The on-mission kernel (build this independently of any FM): the revision-anomaly detector.**
`StatFigure` already stores **vintages** (`vintages_for`). Characterize the distribution of a
series' historical revision magnitudes and flag a new vintage that moves a past figure into the
tail — i.e. surfacing **suspicious silent revisions of official numbers**. That is the
reliable-memory mission directly, needs **no model**, and is the strongest idea in the whole push.
Sensitivity note (elections-grade): flagging an official figure as "unusual" near-implies the
producer faked it — neutral wording + innocent-explanations-first (methodology / base-year / SA
change → auto-filtered via the existing comparability metadata; genuine shock; data error) is
mandatory.

### 2. Official-statistics data — the verified producer directory + dataset catalogues

Extends the 2026-06-12 design (much of which **shipped**: `src/stats/{sdmx,fetch,store,
subscriptions,agencies}.py`, the vintaged `StatFigure`, the Settings → Statistics UI). The new
material is the *actual data*:

- **Producer directory** (`docs/research/statistics/producer_directory.md` + `producers.*` +
  `coverage_matrix.json` + `machine_endpoint_summary.json`): ~152 producers (122 national NSOs +
  30 IGOs), 115 countries, **32 with a confirmed machine endpoint** (29 SDMX + 3 REST-JSON);
  the rest are scaffold leads. Balanced per-continent (de-US-centring holds). This is the
  enrichment target for `src/stats/agencies.py` (currently ~30 representative entries) — safe to
  expand as a **metadata directory** even at scaffold confidence; only live-fetch the verified set.
- **Dataset catalogues** (`datasets_catalog_1.yaml`, `datasets_catalog_2_complementary.yaml`):
  concrete queryable series with example queries, units, SA/NSA, base years, formats. Catalogue 2
  fixes Catalogue 1's **energy** (OWID/Ember/IRENA/EIA) and **governance** (V-Dem, UCDP) gaps,
  plus trade (UN Comtrade), inequality (UNDP HDI), finance (BIS), conflict (UCDP).

**Parser-gap reality (decides usability against our code).** `src/stats/sdmx.py` parses **World
Bank JSON + SDMX-JSON 2.1 only** — *not* SDMX-XML. So:
- **Ingestable today:** ~29 World Bank series (one parser we already have) + Pacific Data Hub /
  ECB-via-`format=jsondata` (SDMX-JSON). The biggest near-free win.
- **Needs JSON content-negotiation:** OECD (SDMX-JSON **1.0**, not 2.1 — verify), IMF (new portal
  is SDMX **3.0**), ABS/ISTAT/BIS (SDMX-JSON 2.1, but ABS needs a UA, ISTAT is 5 req/min).
- **New parsers (each a discrete PR):** **CSV** (trivial, huge payoff — unlocks the *best-verified*
  global data: OWID energy/CO₂, Ember, UNDP-via-OWID; OWID files are wide → need a wide-column→long
  mapping); **JSON-stat/PxWeb** (unlocks all Eurostat + IRENA); **bulk ZIP-CSV** (V-Dem, UCDP,
  refresh-per-release); WHO OData / FAOSTAT bespoke JSON.
- **Deferred (key-gated):** EIA / FRED / UN-Comtrade — user-supplied free key + transport-honesty
  disclosure + airplane gate; US-centric, so low de-US value (Comtrade has a keyless ≤500-row
  preview). Skip the key surface this cycle.

### 3. Diversified, honest data-visualization — the `ooViz` family

Maintainer ask: "so many viz tools exist; we should have very strong, *diversified* visual
proposals." The principle (full framework: `docs/research/dataviz/chart_decision_framework.md`,
grounded in Cleveland–McGill / Munzner / FT Visual Vocabulary / Chartability): **diversify by data
*shape*, then run each candidate through an honesty filter that REJECTS the dazzle-that-lies.** The
reject list is a feature, not a gap: **radar, streamgraph, 3D pie, dual-axis abuse,
regression-implies-cause, bubble-area-as-magnitude, word-cloud-as-primary** — each with an honest
replacement. Hard gate: position > length > angle > area > colour; zero baseline for length marks;
gaps shown never interpolated (H2); no causation implied from co-occurrence (H3); no
magnitude-distorting geometry (H4); deterministic (H5); `role="img"` + a real data table; survives
17 themes + RTL; **no charting libraries / no WebGL** (vanilla SVG/Canvas).

**Working substrate is in hand** (`docs/research/dataviz/`, all tests green as committed):
`honest-charts.js` zero-dep primitives — `pathWithGaps` **is** the planned ooChart gap-handling,
`sqrtAreaScale` **is** the ooMap proportional-symbol sizing, `bin2D`/`fiveNumberSummary`/
`mulberry32` cover hexbin/box/seeded-determinism — plus 18 reference schematics
(`chart-schematics.html`). These are *reference primitives*: adopt into a shared `ooViz` module
and/or cross-check our existing `ooChart`/`ooMap`, don't blindly duplicate.

**Techniques to add, by intent (each honesty-clean, tied to real data):** stacked-area (fixed
baseline) · dot-plot/bump (ranking) · treemap/icicle (keyword families — 2D alt to the 3D
explorer) · histogram/box/strip (distribution) · scatter **points-only** (indicator × indicator,
or indicator × corpus coverage) · Sankey/chord/arc (citation flows → source-laundering) ·
heatmaps incl. a **data-availability matrix** (country × year present/gap — an honesty showcase) ·
**dumbbell/slope** (two vintages = the revision viz; before/after) · population pyramid
(census) · parallel-coordinates (replaces radar) · error-bars/interval-bands for measured CIs.

**Honest viz↔data reconciliations:** choropleth **only for normalized values** (per-capita/rates/%
— a choropleth of raw GDP/counts maps population); **level magnitudes → proportional-symbol map**
(reuses ooMap's point layer); **conflict (UCDP) is georeferenced events → the ooMap points/signals
layer**, not a choropleth; **V-Dem indices carry real CIs → the error-bar/dumbbell uncertainty
viz**; ISO3 producers map to choropleth via `countries.py`, subnational NSO codes do **not** (a
different national-detail surface); energy units are mixed (TWh/GWh/EJ/kWh) → the comparability
guard segments them.

### 4. News / plural-stance source diversity (de-US-centring thread)

`docs/research/sources/` (105 verified rows, `enabled: false`, **all in managed languages** so the
2026-06-18 language gate won't auto-disable them) fills the named `catalog_targets.yml` gaps —
Caribbean, Pacific, sub-Saharan Africa, Central Asia, MENA, S/SE Asia — with **plural stance**
(no mono-stance region remains) and **all nine source types** (incl. igo/data-portal/
government-primary/academic-research). Honesty held: 2 defunct outlets excluded, the Herald-zw
domain caveat carried, lean labelled on only 4/105 (omitted-not-guessed). Two integration notes:
(a) **schema gap** — truly global/transnational sources (ReliefWeb, African Union, CARICOM) don't
fit the *continental* `region` field; consider adding a `global`/`transnational` region value
rather than the current fudge; (b) **dedup** — `statssa.gov.za` appears both here (data-portal)
and in the statistics producer directory (national agency) → seed as ONE source. A
**blocked-by-language** worklist (sw/hi/bn/fa/th/vi/am/…) names which stoplist to grow next to
unlock each region (the parallel "grow managed languages" track).

### 5. Sequenced build plan (one small additive PR per slice, draft onto 0.09)

> **STATUS 2026-06-25:** A-CSV ✅ · B1/B2/B3 ✅ · C1/C2 ✅ · E parsers ✅ · the revision-anomaly
> detector ✅ (all merged — see the BUILD STATUS block at the top of this section). REMAINING:
> A1 (curated `stat_indicators.yml`) · A3 (SDMX live-verify + Pacific/ECB) · **Phase D** (the
> diversified techniques — the `ooViz` primitives exist but aren't wired to a surface).

- **Phase A — stat-data backbone.** A1: curated `configs/stat_indicators.yml` (the ~29 WB series,
  dated + freshness test; pure data, no network — proves catalog→fetch→store→chart on existing
  code). A-CSV: the CSV wide→long adapter + OWID energy/CO₂ (one small parser, biggest payoff).
  A3: verify `parse_sdmx_json` against the 8 SDMX rows; wire Pacific + ECB.
- **Phase B — viz adapter + ooChart honesty.** B1: `StatFigure[] → chart series` (period parsing,
  None→gap, comparability segmentation). B2: ooChart gap subpaths + comparability-break markers
  (reuse `pathWithGaps`). B3: the time-series UI in Settings → Statistics (ooChart + ooTimeScope +
  visible caveat + role=img/data-table).
- **Phase C — choropleth.** C1: ooMap comparability precheck + a distinct "not comparable" hatch.
  C2: "Map this indicator" (normalized → choropleth; levels/counts/conflict → proportional symbols
  via `sqrtAreaScale`).
- **Phase D — diversified techniques.** D1 small multiples · D2 dot plot · D3 dumbbell/slope
  (vintages + V-Dem CIs) · D4 association scatter (no regression line) · later: population pyramid,
  distribution, the data-availability matrix.
- **Phase E — parsers + governance.** JSON-stat (Eurostat + IRENA) → bulk-ZIP (V-Dem/UCDP); bake
  the honesty gate into `ooViz` + extend `test_ui_invariants` (zero-baseline, gaps-not-bridged,
  sr-table, reject radar/streamgraph/3D). Deferred: key-gated sources; the revision-anomaly
  detector (the on-mission slice).

Recommended order: A1 → A-CSV → B → C → D → E. The revision-anomaly detector is the highest-value
*independent* slice and owes nothing to TimesFM.

### Open decisions for the maintainer (genuine rulings, not defaults)

> **RESOLVED 2026-06-25 (built, per "make all decisions"):** 1 = retrospective-only (implemented) ·
> 2 = classical-first, FM-not-built · 3 = neutral/innocent-first wording (implemented) · 4 = CSV +
> JSON-stat parsers built · 5 = choropleth normalized-only / levels→symbols built. **Still open:**
> 6 (global/transnational region value) · 7 (key-gated EIA/FRED/Comtrade — deferred this cycle).

1. **Forecasting at all?** Confirm the expectation/anomaly, **retrospective-only** stance (band
   never crosses the last observation) — or rule it out entirely as too close to prediction.
2. **Classical-first, FM-maybe-never** for statistics — agree? (recommended: yes.)
3. **Sensitivity wording** on flagging official figures/revisions as "unusual" (neutral,
   innocent-explanations-first) — acceptable on *government* numbers?
4. **CSV + JSON-stat parsers in scope** (they unlock the best-verified global data) — yes?
5. **Choropleth normalized-only** rule (levels → proportional symbols) — agree? (recommended: yes.)
6. **`global`/`transnational` region value** in the source schema — add it, or keep the fudge?
7. **Key-gated stat sources** (EIA/FRED/Comtrade): build the key surface, or skip this cycle?

---

## Content-provenance class — descriptive ingestion-channel metadata (maintainer concept 2026-06-26; designed-only)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/catalog/provenance.py` carries the closed set (`WEB, WIKIPEDIA, NEWSLETTER, STATISTICS, CITED, LAW, HAZARD`) plus the channel-implied tags and the idempotent boot heal.

> **The idea (maintainer):** ingest a metadata dimension for *content provenance* — classify each
> item by WHAT KIND of content/channel it is: newsletter, online article, online statistics, etc.
> **Verdict: worth doing, and unusually well-aligned** — provenance is already a core value prop here,
> and this is the cleanest possible metadata to add because **it is an asserted FACT known by
> construction** (the ingest path KNOWS the channel/format), so it needs **no classifier, no heuristic,
> no fabrication**. It is also corroborated by the keyword-engine / IR research
> (`docs/research/keywords/`): Aleph and Datashare both make content **type/format a PRIMARY facet**, and
> the strategy's P4 ("faceted retrieval", `docs/design/KEYWORD_ENGINE_OPTIMIZATION_STRATEGY.md`) already
> calls for it — so this folds naturally into that facet track.

### The one honesty rule that makes it safe
A provenance class is **descriptive, never a quality/credibility judgment.** "newsletter" is a *channel*,
not "less trustworthy"; "official-statistic" is a *format*, not "more true." So: a controlled vocabulary,
**no score, no ranking, and explicitly NO "reliability by type."** It states *how the content arrived*,
nothing more — which keeps it inside the no-composite-score + no-fabricated-metadata non-negotiables by
construction.

### Two tiers (kept separate, like the existing asserted-vs-deduced metadata convention)
- **Tier 1 — provenance class (ASSERTED, certain) — the thing to build.** A controlled vocab set at
  ingest by the path that creates the row: `web-article` (RSS/crawl) · `newsletter` (.eml/mailbox) ·
  `wiki` (per-edition) · `discovery` (DDG) · `official-statistic` (`StatFigure`) · `law` · `market`
  (`CommodityPrice`) · `weather`. Known by construction = zero inference.
- **Tier 2 — content GENRE (DEDUCED, later, optional, labelled-unreliable).** "opinion vs reporting vs
  press-release vs explainer" *from the text* — LLM-perception territory; a SEPARATE, labelled layer if
  ever built. **Never conflate Tier 2 with Tier 1.**

### Current state + the gap (code-verified 2026-06-26)
The dimension **half-exists and is underused**:
- `Source.source_type` is a real, **indexed** `String(50)` (`models.py:425`, `idx_source_type`) **already
  used** — stats sources are set to `"statistics"` and queried by it (`api/stats.py:404`). Catalog
  sources get a type from their spec.
- But it is **inconsistent**: the newsletter source is created with **no** `source_type`, so it defaults
  to `"news"` (`api/ingestion.py:181`) — i.e. **newsletters are currently mislabeled as news**; manual
  source-adds also default to `"news"`. So `source_type` is not yet a reliable provenance dimension.
- Content also lives across **two shapes**: Article-backed types (web, newsletter, wiki, discovery)
  distinguished only by source, plus **separate richly-typed tables** (`StatFigure`, `CommodityPrice`,
  law docs, `WikiRevision`).

So the gap is **consistency + a unified, queryable facet across all of it** — not a greenfield build.

### Build shape (additive, cheap-first)
- **S1 — enrich `source_type` into the controlled vocab + populate it correctly per ingestion path +
  deterministically backfill** existing rows from their source domain (reserved newsletter domains,
  `*.wikipedia.org`, etc.). No migration (the column exists). Fixes the newsletter-as-"news" mislabel as
  a bonus. `idx_source_type` already makes the facet fast.
- **S2 — expose it as a facet** in search/analysis (fold into the keyword-engine P4 facet work).
- **S3 — "reading diet BY TYPE"** — extend the existing `analytics/concentration.py` Gini/top-share
  self-audit ("your corpus is 60% web, 22% newsletters, 11% official stats, 7% wiki"). High journalist
  value, on-mission, de-US-centring-adjacent.
- *(later)* a **denormalized per-article `provenance_class`** column only if perf needs it without a
  join (a scaling/denormalization call, gated like the keyword rollups). Keep the separate typed tables
  **rich** — the goal is a consistent facet ACROSS them, not flattening (the Desk lesson).

### ⚠️ Backward-compatibility of database import/export (maintainer asked 2026-06-26 — code-verified)
**Bottom line: NO, it does not break import/export backward compatibility.**

- **S1 (enrich the existing `source_type` values): ZERO compat impact.** `source_type` is an existing,
  indexed `String(50)` with **no enum/CHECK constraint**, **already carried by the additive-restore merge
  engine** (`backup/merge.py:320–324` lists `source_type` in the `INSERT INTO sources (…)` and selects
  `i.source_type`) and already present in the whole-file `oo-backup-2` snapshot. S1 only changes
  **values** (`"news"` → `"newsletter"`), never the schema — so **no migration, no merge-map change, no
  export-envelope change.**
  - *Old backup → new app:* restores fine; an old backup's newsletter sources arrive typed `"news"`, and
    re-running the S1 backfill enriches them (forward-only, the established pattern — like keyword
    counters / baseline tags / sentiment). Graceful, never a break.
  - *New backup → old app:* restores fine; an older app stores `"newsletter"` as a plain string (no
    constraint) and its `source_type` logic (the stats filter) is unaffected.
  - *Merge conflict:* sources match by **domain**; "local wins entirely, differing incoming fields are
    REPORTED, never applied" (`merge.py:304`) — so a differing `source_type` for an existing domain is a
    **reported conflict**, never a silent overwrite or corruption.
- **The optional later per-article `provenance_class` column: also compatible — via the project's proven
  additive-column discipline** (exactly how `detected_language` / `sentiment_score` were added): a
  **nullable** column + an Alembic migration + a boot self-heal (`ensure_*_columns`) + a deterministic
  backfill. It must be added to `_merge_articles`' explicit column map (one line, as `source_type`
  already is for sources). **The ONE verify-before-build for THAT slice:** the merge SELECTs incoming
  rows by **explicit column name** (`SELECT i.<col>`), so restoring an OLDER backup whose `articles`
  table lacks the new column would error UNLESS the staged copy is migrated to head first — which the
  shipped **cross-version restore floor + staged upgrade** (RC-gate T4) already does. **Verify that the
  staged-upgrade runs the migration on the incoming backup BEFORE the merge selects the new column**
  (almost certainly yes given T4; confirm before shipping the per-article column).
- **Export (CSV/JSON, the versioned envelope WP2/RM-15): additive — a new key/column** that unknown-field-
  tolerant consumers ignore; bump the envelope schema version if it's promoted to a documented field. No
  break.

### Honesty guardrails (binding when built)
Descriptive controlled vocabulary, **no score / ranking / reliability-by-type**; **asserted-by-
construction** (the ingest path sets it), a deduced fallback ONLY where a source's channel is genuinely
unknown and then **labelled deduced**; the separate typed tables (stats/markets/law) stay rich (unify the
FACET, don't flatten the data); type labels ×12 i18n; the backfill is **deterministic** (from the source
domain), never a guess.

### Open questions for the maintainer
1. The exact Tier-1 vocabulary (the list above — add/rename any?).
2. Build the **per-article denormalized column** as part of this, or defer it until a join proves too
   slow (recommended: **defer** — S1's enriched `source_type` + the `idx_source_type` index already make
   the facet fast; denormalize only if the rollups need it).
3. Fold S1–S3 into the keyword-engine **P4 facet** track, or run it as its own small series?
   (recommended: **fold in** — same facet machinery, one surface.)

---

## Secondary-source auto-integration — the `cited` provenance class (maintainer 2026-07-01: "when a source has inside secondary sources, they'd be automatically integrated as new sources … manage how to tag each"; SLICE 1 SHIPPED)

An article's outbound links **are** its secondary sources ("the sources' sources"). This turns the
ones the corpus cites enough into new sources, tagged with a distinct **`cited`** content-provenance
class (an extension of the section above). **Maintainer chose "go" on the proposed defaults 2026-07-01**
(the AskUserQuestion tooling failed; defaults stated + unobjected + confirmed):

- **Independence = DISTINCT CITING SOURCES, never article count** — a single chatty source citing a
  domain in 20 articles is ONE independent citer (the same anti-false-triangulation principle as the
  source-laundering card). This is the key improvement over the pre-existing `citation_channel`
  (`src/discovery/channels.py`), which counts distinct **articles** and emits review **candidates**
  (`SourceCandidate`); that channel stays as-is (the Desk lesson — nothing removed).
- **Tagging = a descriptive `cited` provenance class + a citing TRAIL, never fabricated topical tags**
  (`source_type="cited"` + `tags="cited"`; the trail — who cited it — is derivable from `article_links`
  on demand, so no new table). `cited` is a **channel**, not a quality/credibility judgement (a widely-
  cited primary source and a laundering hub look identical here; the user judges). `reliability_score`
  is left **NULL** (never a fabricated score). It becomes a filterable bucket in the Articles toggle.
- **Never auto-scraped:** a promoted source is created **`enabled=False`**. Registration is metadata-only
  (zero network); enabling it to fetch stays the user's consented choice.
- **Filters + dedup:** commerce/social storefronts excluded (`is_commerce_domain` / `is_social`);
  dedup against existing sources is **alias-aware** (`is_equivalent_domain`, so bbc.co.uk is not
  re-created when bbc.com exists).

**SLICE 1 SHIPPED (2026-07-01):** `src/catalog/provenance.py` gains the `CITED` class;
`src/discovery/cited_sources.py` (`cited_domain_stats` + `promote_cited_sources`, distinct-source
gate `OO_CITED_MIN_SOURCES` default 2, `dry_run` preview, idempotent); `POST /api/sources/promote-cited`;
a "Register cited domains as sources" action in the Insights → Sources ("Most-cited sources") panel +
the `cited` bucket in the Articles toggle. **PERF (proven):** the citing-source map is a **covering
index-only scan** of `articles(source_id)` (`idx_article_source_id` = `(source_id, rowid=id)`), so it
never drags the encrypted article rows through the codec (the column-order decrypt trap); the link scan
touches only `article_links`. Tests: `tests/test_cited_sources.py` (5, every lane) + `test_provenance_class`
(the `cited` class) + `test_repo_invariants::test_cited_secondary_sources_auto_integration`.

**REMAINING slices (for later):** (S2) a **background task-manager job** for a very large corpus (the
synchronous endpoint is fine for a user-triggered pass, but the 2026-06-27 field diagnostics show
analytics freezing at ~2k articles — a full pass on a big corpus should be a visible/cancellable job);
(S3) **denormalize `citing_source_id` onto `article_links`** (like `KeywordMention.source_id`) to make
the stats a pure covering scan with no `articles` read at all; (S4) surface the **citing trail** (who
cites a promoted domain) in the Sources view + a per-source "cited by N of your sources" line; (S5)
optionally wire the dormant `external_sources` resolution table; (S6) a **per-content-type** citer-gate
default (newsletters cite few links — the same calibration point as the "Latest" section above).

---

## Home "Latest in your corpus" section — a recency LENS + a transparent substance FILTER (maintainer concept 2026-06-26/27; designed-only, shaped over discussion)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **SHIPPED.** `src/analytics/latest.py` + `/api/insights/latest` + `#home-latest-panel`, with the script-aware length rule, the near-dup collapse and the user-set gates this section argued for. The S0 calibration diagnostic (`src/analytics/article_length.py`) also shipped.

> **The idea (maintainer):** a "latest news" section on the Home tab that **avoids very short
> click-bait** by selecting on **article length** + **the number of in-article sources**, with the
> **criteria clearly marked** and **user-adjustable by tag + content type**. Anticipated by the UI-rethink
> ruling ("'most recent' articles by TAG" as a Home-dashboard section, `CLAUDE.md`). Reuses the
> **content-provenance class** (above) + the keyword-engine **P4 facet** machinery + the shipped
> **near-dup** signal. **Build this as ONE section folding in everything below.**

### Two hard framings that keep it legal under the ethos
1. **A recency LENS, never a reweighting of the corpus.** "Cross-time recall is sacred — no feature may
   bias toward recent data / make old data second-class." Home is the *redundant launchpad* (invariant
   #8), so a "latest" strip is navigational while **search + analytics stay time-neutral.** Label it
   **"Recently collected" / "Latest in your corpus"** — a fact, not "Breaking news." It **complements**
   the analytic Briefing (measured Leads) with **raw chronology**.
2. **The substance gate is a TRANSPARENT FILTER, never a quality/click-bait SCORE.** No click-bait
   detector (banned, like the quarantined credibility analyzer; "name the shape, never the verdict").
   Two **gates** the user sets and sees (≥ min words AND ≥ min cited-sources): **order stays recency**
   (`created_at`), length/sources only decide *in or out*, **each shown article displays its real
   values** ("1,240 words · 7 cited sources"), the active filter is stated, and the app **never labels
   anything "click-bait"** — an excluded item simply doesn't meet the *user's* thresholds.

### Which date = "latest"
Order by **`created_at`** (when WE collected it — un-spoofable, a fact about our corpus), **not**
`published_at` (source-claimed, often missing/back-dated/spoofable; it imports the source's recency
framing). Show `published_at` as **secondary, source-asserted** (the two-class metadata convention). The
existing `/api/articles?sort_by=date` orders by `published_at`, so a true "recently collected" view needs
a small backend add (a `created_at` ordering / a dedicated `recent` endpoint).

### The two substance criteria (both REAL, stored, indexed facts — code-verified)
- **Length** = `Article.word_count` — stored, **indexed** (`idx_article_word_count`), populated for web
  (`ingest/pipeline.py:157`) + newsletters (`ingest/email.py:333`).
- **In-article sources** = the count of the article's **outbound `ArticleLink` (external) rows** — the
  reader's "Sources this article cites" (established cheap count pattern, `api/link_analysis.py`). Honest
  limits: an *approximation* of "sources", **gameable** (link-stuffing), **content-type-dependent** →
  a tunable filter, never a truth signal. **NEVER** `external_sources.credibility_score` (a banned
  fabricated score in the schema).
- **⚠️ CJK/Thai length catch (from the 2026-06-27 diagnostics):** `word_count` is `len(text.split())`,
  which is **meaningless for unsegmented languages** (zh = 5,137 kw + th = 3,168 kw are "unsegmented" in
  the engine report; a long Chinese article scores as a handful of "words"). A naïve global "min words"
  gate would **wrongly drop zh/th articles as too short.** Fix: make the length signal **script-aware**
  (use a character count for unsegmented languages, or per-language/per-type thresholds, or don't
  word-gate unsegmented langs). Bake this in.

### User-adjustable + faceted (where content-provenance becomes load-bearing)
- Thresholds (**min words**, **min cited-sources**) are user controls with **per-content-type defaults**
  (honest, not cosmetic: a global "≥3 sources" would unfairly exclude newsletters, which cite few
  outbound links by nature — e.g. web-article ≥300w/≥2 sources, newsletter ≥400w/≥0 sources), each
  overridable. Faceted by **source tags** + **content-provenance type**.
- **Scope of "news":** likely the article-like provenance classes (web + newsletter); "latest" means
  something different for wiki edits / stat figures / law docs (they could be their own mini-streams).

### NEW refinements from the discussion (build these in)
- **Near-duplicate collapse (the biggest practical win):** a raw reverse-chron feed is mostly **wire
  reprints** — the 2026-06-27 cards show real coordination (echo_chamber/source_laundering across
  Swedish + Serbian + Montenegrin outlets). Collapse near-identical copies into **one fresh story**
  ("+N near-identical copies across M outlets — show all"), reusing the shipped
  `src/signals/near_dup.py` (MinHash+LSH) — the reprint count is itself a signal. Less firehose, more
  on-mission.
- **Global vs "latest in what you follow":** the corpus is strongly **non-Anglophone** (by keyword
  volume sv › en › el › sr › zh › hu …, EN only #2), so a flat latest isn't English-dominated but IS
  **high-volume-source-dominated.** A **tag/topic-scoped** ("latest in what you follow") or
  per-type/per-language-balanced latest is more useful + less of a firehose than a flat stream — and
  softens the de-US bias without the heavier "diversify by country" machinery. **Recommended: faceted /
  followed, not a flat global stream** (offer global as one facet).

### Honesty guardrails (binding when built)
- Word/source counts are **structural signals, not quality or truth** — *a long article isn't
  necessarily good; a well-sourced one isn't necessarily true; a short one isn't necessarily
  click-bait.* State it. **De-US / aggregator bias** disclosed (or diversified per type/country).
  **Surface, don't silently hide:** prefer showing filtered-out items **dimmed/collapsed with their
  values** over invisible hiding. **OPEN QUESTION (maintainer):** dim-with-values vs fully hide
  (recommended: **dim/collapse + a toggle to fully hide**; default visible-but-de-emphasized). Honest
  young-corpus/empty state; offline-safe (a local query; zero-network Home preserved); labels ×12 i18n.

### What exists / the gap, and an HONEST calibration blocker
`word_count` (stored+indexed+populated); the per-article external-link count (`link_analysis.py`,
cheap when **bounded to the recent candidate set**); the Home panel pattern (`loadHome` → a
`loadHomeLatest`, re-run by `refreshHomeLive`); the recency query is **cheap** (the 2026-06-27 perf shows
`/api/articles` at 17 ms, FTS at 12 ms — safe to add even though the existing Home analytics are slow).
**Calibration blocker (honest):** NO current diagnostic export carries the per-article `word_count`
**distribution** or in-article-link counts (the debug bundle's corpus block is just
`{articles, sources, keywords}`); the only anchor is **~190 content-words/article average** (post-
stoplist). So picking real default thresholds needs a **small new article-length diagnostic** first.
**Slices:** **S0** an article-length diagnostic (word_count + outbound-link distributions, per content
type) to set honest defaults → **S1** the recency endpoint (`created_at` + `min_words`/`min_sources` +
tag/content_type facets + the script-aware length rule + near-dup collapse, returning each row's
word_count + source count) → **S2** the Home panel (visible criteria + per-item values + controls +
caveats) → **S3** per-type defaults + the followed/faceted scope + the dim/hide toggle. **Fold into the
content-provenance + keyword-engine P4 facet track.**

---

## Field diagnostics 2026-06-27 — measured findings & actionable items (a ~2,259-article live scrape) — ARCHIVED

> Moved verbatim on 2026-09-07 to
> [`docs/archive/future-developments/FIELD_DIAGNOSTICS_2026-06-27.md`](archive/future-developments/FIELD_DIAGNOSTICS_2026-06-27.md) — it was an
> embedded historical ledger, not design intent. Nothing was dropped. Its still-open items are
> tracked on the live boards (`CLAUDE.md` Open queue · `docs/ROADMAP.md`).

## 2026-07-12 planning program — storage 5 TB v2 + the optimization designs (maintainer↔Fable-5 planning session; DESIGN-ONLY)

> **Status re-check 2026-09-07 (docs-hygiene + reality-check pass):** **EXECUTED, despite this section's "DESIGN-ONLY" banner.** Every buildable-now core landed: `src/analytics/conjunction.py` (the Conjunction Lens), `src/briefing/leads.py` (Leads 2.0), `src/analytics/skeleton.py` (fingerprints) and `src/ingest/tor_throughput.py` (the Tor ladder). What remains is operator- and browser-gated, not undesigned.

A dedicated planning-only dialogue (held while the S1–S6 autonomous program ran; the
maintainer's instruction was "don't code — only planning") produced a coherent optimization
program. **The full designs of record live in two docs — read those, not this summary, before
building:**

- **[`docs/design/STORAGE_5TB_PLAN.md`](design/STORAGE_5TB_PLAN.md)** — the storage plan of
  record for 5–50 TB encrypted corpora, reconciling the original A→B→C sketch with the
  internet-connected research report saved VERBATIM at
  [`docs/research/storage/STORAGE_5TB_RESEARCH_2026-07-12.md`](research/storage/STORAGE_5TB_RESEARCH_2026-07-12.md)
  and with the tree (S2.6's `5TB_ARCHITECTURE_REVIEW.md`, S3.4's `DB10_RETENTION_VACUUM_MEMO.md`).
  Headlines: the corpus/index ATTACH split is DEAD (WAL forfeits cross-file atomicity — the
  durable file stays ONE file; only disposable/immutable pieces split out); the split-out FTS
  index must be CONTENTLESS-DELETE (external-content cannot cross ATTACH; verified snippet-safe
  for the article index); text offload (Phase C) is **no longer mandatory BY SIZE** — the
  ~17.5 TB figure is the ceiling at a 4096-byte page, and DB-10 §1b's ruled `page_size=16384`
  moved it to **64.00 TiB**, so 5 TB is 7.1% of one file (REFRESHED 2026-09-07,
  [`design/STORAGE_5TB_REFRESH_2026-09-07.md`](design/STORAGE_5TB_REFRESH_2026-09-07.md); Phase C
  is re-scoped to a working-set lever gated on the DB-10 §6 footprint split) —
  and re-primitived as a PACKED (~8–16 MB containers), KEYED-addressed (HMAC under a
  passphrase-derived key — the confirmation-attack fix), OOENC2-encrypted, per-source-zstd
  (versioned encrypted dictionary registry) content store with blob-first writes + mark-and-sweep
  GC; FTS HASH-SHARDING is CORE design (time-neutral, honors cross-time recall), prototyped at
  50–100 M synthetic docs BEFORE commitment; a documented KDF hierarchy derives every crypto
  domain from the ONE passphrase. Empirical overrides recorded: DuckDB's "native encryption"
  stays refuted-for-writes per our P2.4 test (the httpfs gate stays); OOENC2 replaces age for
  packs (age = fallback). Watch list: sqlite3mc (ChaCha20, no-AES-NI laptops — benchmark-only),
  libSQL (wait for stable), wangfenjin/simple as an FTS CJK tokenizer. Six maintainer rulings
  tabled in the plan §8.
- **[`docs/design/PLANNING_2026-07-12_OPTIMIZATION_PROGRAM.md`](design/PLANNING_2026-07-12_OPTIMIZATION_PROGRAM.md)**
  — everything else, each section a design of record: §1 the multi-keyword **Conjunction Lens**
  (corpus algebra over N keywords feeding the analysis window + conditional trends / vocabulary
  contrasts / silence lens / lead-lag, three cost tiers); §2 **Leads 2.0** (evidence chips,
  transparent lexicographic ordering + user sort, user-owned major-lead floors — default n≥50 ∧
  ≥5 sources, lifecycle deltas, story clustering, a Settings → Leads subtab); §3 **keyword
  fingerprints** (the same-keyword-SKELETON echo tier: stored exact fingerprint + MinHash over
  keyword-ids + ordered skeletons via first_offset, a skeleton_echo card, ring-bridged
  cross-language phase 2); §4 **search-at-scale instrumentation FIRST** (per-search timing
  breakdown before any optimization — "the logs will tell you the honest truth"); §5 **Tor
  throughput** (token-bucket bandwidth ladder — ordering never exclusion; segmented HTTP-Range
  over isolated circuits; measured mirrors); §6 the **three-tier UI verification model + the
  AppVM recursive improvement environment** (maintainer: "we should go for it") with its four
  BINDING safety lines (synthetic-encrypted corpus only; the REAL corpus never enters an agent
  session; app stopped across branch switches; airplane default) and the fork-3 amendment
  ("Gecko-verified (VM) · awaiting human UX pass"); §7 **power profiles** (Low/Optimized/Max,
  user-activated, a published transparent knob table, suggest-never-silently-switch); §8 the
  **LLM keyword triage** design (head-first ~100–200 K keywords, constrained echo-validated
  verdicts, JSONL export-only — never the trusted index, canaries, the
  ai-proposed·claude-verified·maintainer-merged provenance chain) + the **SEVEN-model bench**
  (frozen stratified ~400–500-keyword batch, ~50 maintainer-graded anchors, Ollama timing
  fields passed through verbatim, the ETA formula, tag+digest verification — the bench refuses
  uninstalled tags, the translategemma ring-translation side-bench); §9 the recommended
  adoption sequence.

Workflow rulings recorded the same day: all coding via Claude Code CLI (Opus 4.8, max effort);
the web Fable-5 instance does planning/design and writes the briefs/kickoff prompts. Everything
above is gated behind the S1–S6 program's completion and the STALENESS GUARD (verify against
the tree before building).

## Legacy single-file import — scheduled for REMOVAL (maintainer ruled 2026-07-29)

> **Cross-reference (2026-09-07):** pairs with *"Remove the legacy single-file backup RESTORE"* (2026-07-01) near the top of this file.
>
> **RULED 2026-09-15 — Q215 ⛔ = a KEEPS THE RESTORE HALF FOREVER, so this section is a
> RECORD too.** The 2026-07-29 ruling («the legacy imports will soon be removed. no need to
> touch them») was about not investing in them; the 2026-09-15 sheet answered the removal
> itself, and answered keep. `S04-04` (2026-09-16) built on that and removed nothing —
> `POST /api/backup/legacy/restore`, `restore_legacy_path` and the unified Import's
> `kind: "legacy"` queue item all stand, and the format bump only ADDED to the set of
> accepted schemas. Register entry `C1`'s 0.7 authorisation is in open CONFLICT with that
> and `RC02` ⛔ came back blank, so the conflict is listed and stays PENDING — never
> defaulted, and never resolved by a session that merely noticed it.

**Ruling (verbatim intent): "the legacy imports will soon be removed. no need to touch them."**
Recorded here so the removal is not lost and so no future session invests in that path.

**What is being removed** — the legacy single-file (OOENC1, ≤ 2 GiB) *import* path:

- `POST /api/backup/legacy/restore` (`src/api/backup_v2.py:269`) — a synchronous, blocking
  server-side restore of one legacy archive discovered by the import scan.
- The `doLegacy` branch of the unified Import dialog (`src/static/app.js:6151-6156`) and the
  `ux-i-legacy` checkbox row that `_uxImScan` builds for it.
- The `legacy_backup` classification in `src/backup/import_scan.py` once nothing consumes it.

**Why it is the right thing to remove, not merely tidy:**

- It is the ONE import kind that can never show real progress or a rate — a single blocking POST
  with no status endpoint to poll (`app.js:6154`), so it paints an indeterminate bar and waits.
  Every other kind is a pollable background job.
- It does not pause background collection and passes neither `reindex_commit_batch` nor
  `reindex_workers`, so it is strictly slower than the volume path for the same corpus.
- It cannot participate in the server-side import queue (2026-07-29 ruling 13) without being
  re-shaped into a job first — work that would be thrown away by the removal.

**Constraints on the removal (the Desk lesson — never silently lose a capability):**

- Legacy single-file archives were the ONLY backup format before the OOENC2 streaming-volume path,
  so this is a MIGRATION path, not a redundant one. Remove it only once either (a) the maintainer
  confirms no legacy archive remains that anyone might restore, or (b) a one-way "convert a legacy
  archive to a volume set" step exists.
- `read_artifact` accepts legacy formats FOREVER (D7, wired into restore at `backup_v2.py:118`) —
  that acceptance is a separate, load-bearing guarantee and must NOT be removed with the endpoint.
- The 2 GiB legacy *create* path is already UI-unreachable and is tracked separately in
  [`docs/archive/design/UNIFIED_IMPORT_EXPORT.md`](archive/design/UNIFIED_IMPORT_EXPORT.md); the two removals
  should land together.

Until then: **do not invest in the legacy import path** — no progress plumbing, no pause/stop, no
queue membership, no rate display. See
[`docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-29_IMPORT_PERFORMANCE.md`](design/AUTONOMOUS_SESSION_BRIEF_2026-07-29_IMPORT_PERFORMANCE.md)
§9 (scope fences).

---

## The Bulletin — a periodic corpus document (maintainer design session 2026-07-31; BUILD ORDER SHIPPED 2026-08-01, extended 2026-08-11/12)

Design of record: [`docs/design/BULLETIN_DESIGN_2026-07-31.md`](design/BULLETIN_DESIGN_2026-07-31.md)
(21 sections, 17 maintainer rulings). This entry carries the **why** and the open remainder;
the spec carries the what, and [`docs/ROADMAP.md`](ROADMAP.md) §4 carries the status board.

A document generated from the corpus over one closed period, deterministic first, with a
removable local-LLM narration layer and an owner-only evidence archive.

**Why it exists.** Every other surface answers a question the reader brought. This one answers
"what did my corpus hold this week" — the question nobody asks because there is nowhere to ask
it, and the one a periodic instrument is uniquely able to answer. It is also the only artifact
in the app designed to *leave* the machine, which is why most of its design is about what the
document must say about itself before anyone else reads it.

**The load-bearing decisions, and why they went the way they did:**

- **NAME.** "Bulletin", chosen so that "Synthesis" keeps its existing meaning (the shipped
  selection tool) and NOTHING existing is renamed. "AI summary" was rejected as a mislabel: the
  document is deterministic-first, and its narration is off below the hardware gate.
- **WINDOWS — the rising window EQUALS the coverage window.** The proposed
  fraction-of-period ratios were refuted with a worked example rather than on taste: a story
  peaking on day 2 sits inside its *own* baseline and reads as FALLING in the edition covering
  its own week, and 6/7 of corpus time never contributes to any rising signal at all.
- **HOURLY IS BLOCKED, NOT TWEAKABLE.** `KeywordMention.observed_on` is a `Date` — the time is
  destroyed at write — and `created_at` cannot substitute because re-index deletes and reinserts
  every row stamped `now()`. Daily is the floor cadence, and it is a schema fact, not a setting.
- **THE AI SETTING IS A TIME BUDGET, NOT A COUNT.** Deterministic counts stay exact and uncapped;
  only narration is sampled. A count would have to be translated into time by the operator using
  a number nothing had measured.
- **TWO LAYERS, MEETING BY ADJACENCY.** Narration sits *beside* the story facts it narrates,
  never interleaved, so a reader can always see which sentences a model wrote. "Removable" is an
  asymmetry, not a docstring: turning narration on ADDS keys and changes no number already there,
  which is why a guard asserts exactly that rather than asserting the layer is optional.
- **NO "TOP STORY", EVER.** That is where an implicit composite score creeps in. Ordering is the
  disclosed `explain_order` tuple and the section header states its method. The framing verb is
  "what rose in this corpus", never "what trended".
- **A CROSS-TIME COUNTERWEIGHT IS STRUCTURAL.** A periodic document trains a reader that recent
  equals important. `through_time` exists to push back — a lens, never a reweighting.
- **THE PUBLISHED ARTIFACT CARRIES EXTERNAL IDENTITY ONLY.** A local article id resolves to a
  *different* article on a recipient's install, so a local link would send a reader to the wrong
  thing with no way to notice. Where no source URL exists the document prints no link at all
  rather than one that lies.
- **AUTOMATION REACHES A DRAFT AND STOPS.** The operator is the byline. Excluding a section
  RE-RENDERS from the saved record rather than editing output, so a published number is always a
  number the record contains — and the document states that it is a selection, because a reader
  cannot see an omission.

**OPEN QUESTIONS (§20) — ALL FIVE RULED 2026-09-07. The list is closed; the answers are kept
here because a closed question that vanishes is one the next session re-opens.**

1. **Final section list.** → **RULED: the eight shipped sections**, in order
   (`rising_concepts · across_channels · country_coverage · by_topic_tag · changes_of_record ·
   alerts · through_time · cards`), `cards` deliberately last. Pinned by a guard so an addition
   is a deliberate edit of the ruling; adding one is still a one-line registry edit.
2. **An introduction — one, templated, or none?** → **RULED: NARRATED BY THE MODEL**, over the
   edition's own figures, with the deterministic template beside it that every Layer-B sentence
   has — so a document produced below the hardware gate still opens with a paragraph. An
   invented figure is dropped; the prompt forbids naming a leading subject.
3. **Mail sending — never, or opt-in later?** → **RULED: NEVER.** No outbound mail path is added.
   Sending is real egress that reveals the operator to a mail provider, off Tor, with stored
   credentials — a new egress surface for a document the user can already export. Download plus
   the paste digest stays the exit. A closed question, not a deferral.
4. **Should Layer A be available BELOW the hardware gate?** → **RULED: YES.** The gate covers
   NARRATION only. `bulletin_available()` now returns two verdicts — the document and the model —
   each with its own reason and caveat, because below the bar they are opposite answers.
   `LAYER_A_REQUIRES_CAPABLE_HARDWARE` is `False` and keeps exactly one read; the narration
   verdict is a hardware fact and reads it nowhere.
5. **Review-screen UX.** → **RULED: the checkbox-per-section / per-story screen with
   per-sentence verdicts**, as shipped. The introduction joined it as a reviewable unit in the
   same pass.

**SHIPPED SINCE (2026-09-07):** §14's Layer-B **`BackgroundJob` with a persisted cursor** —
narration ran inline inside the generate request, which is right for a bounded story cap and
wrong for a long run; it does not repeat the abort-to-done bug the design record warns about (an
outage never advances the cursor, and after ten in a row the run RAISES). And **§18's
export-privacy enumeration** before a first evidence archive leaves a machine, per artifact, with
a tri-state that keeps NOT-MEASURED apart from absent.

**REMAINING — and none of it is a build this session could do.** (S1) the maintainer
**click-through** of the Settings section and review screen: every frontend slice in this stack
shipped browser-unverified per fork-3. (S2) the §6.3 time budget rests on a guess until
`/llm-bench` is run on a GPU machine *and* a slow one. (S3) **whether redistributing publishers'
full text** in the annexes ZIP is the operator's to do — a question about each publisher's terms,
raised by the §18 enumeration and deliberately not answered by it; recorded in the Open queue with
its options, and a ruling would change a default rather than build a mechanism. (S4) converting
the remaining **card producers** to the period seam: `run_all_bounded` takes an `as_of` and five
producers honour it, every card states which window its figures came from, and the rest is
ordinary work behind an existing seam.

## Keyword engine (maintainer, 2026-09-30, `R105`, `R106`, `R107` and `R110`)

- **A dedicated session on the engine's inner workings, logic and defaults** (planned, not started; it starts after v0.5.0 ships, `R110`): the maintainer finds the engine buggy and its sorting wrong, and keywords are the core of the app. The brief is the list of known problems in the `OPEN_QUEUE.md` entry «A DEDICATED KEYWORD-ENGINE SESSION IS PLANNED».
- **The keyword-log triage on the largest instance (about 2 million articles) before v0.7 rolls out** (maintainer, 2026-09-30 20:13 UTC): planned so it is not forgotten. It needs the diagnostics «all keywords» export to stop crashing on a large corpus first, and a way to get the file in (the Claude CLI). See the `OPEN_QUEUE.md` entry «A DEDICATED KEYWORD-ENGINE SESSION IS PLANNED».
- **Evaluate `sudachipy` for Japanese keywords** (`R105`): keywords keep `janome`; search already uses `sudachipy` (`PF12`). Measure cost, word quality and the re-index a switch would cost before any change; the maintainer asked for the potential gains to be marked for evaluation.
- **An offline resolver that reads a Wikidata download** (`R106`): kept in the kinds design's independence plan (tier T4), measured before it is promised.
