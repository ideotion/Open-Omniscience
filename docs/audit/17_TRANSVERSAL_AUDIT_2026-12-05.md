# Transversal audit — edition 11 (docs coherence at the 0.5.0/0.5.1 state)

**Date:** 2026-12-05 · **Base:** `main` at `940a9896` · **Status: report-only — no fixes applied this session** (the same commissioning convention as edition 10; fixes belong in their own PRs).

**Method and its honest limits.** A single-session transversal re-derivation of the
cross-cutting documentation claims, read entirely through the GitHub API at the base
commit — no local checkout existed in the audit environment (sandbox egress blocked),
so **the repo's own tooling did not run this session**: `scripts/planned.py`,
`scripts/lessons.py`, `scripts/i18n_report.py`, the ledger checks and `pytest` were
not executed; CI runs them per PR. Every claim below carries a provenance tag per
`docs/audit/15`'s convention: **[CODE-READ]** (read from the tree via the API),
**[MEASURED]** (a value taken from an API response, not assumed),
**[ARITHMETIC]** (derived by the stated rule), **[HYPOTHESIS]** (none were needed).
Where a measurement was impossible in this environment it is recorded as such (O3)
rather than approximated.

**Scope.** Cycle&#8596;version mapping; stage/maturity claims; the v0.5.0 date claims;
locale claims; HISTORY TOC anchors; the audit ledger itself; the ledger mechanics;
the translated-docs tree (`docs/i18n/`); plus the disposition of the 2026-10-08
docs-consistency sweep (PR #1338, closed) against today's tree.

---

## 1. Verified coherent (positives)

1. **The cycle&#8596;version mapping is consistent everywhere it appears.**
   [CODE-READ] `docs/CHANGES.md` header: "since then each `0.N` cycle has closed with
   `v0.N.0` … the `0.5` cycle produced **`0.5.0`, the investigator's desk**". All five
   release headings match (`0.5.0`/`0.5`, `0.4.0`/`0.4`, `0.3.0`/`0.3`, `0.2.0`/`0.2`,
   `0.1.0`/`0.09`). `docs/CONTRIBUTING.md` states the rule and extends it to 0.5;
   `RELEASE_0.4_GATE.md` is cited as ground truth. The 2026-10-08 fix has survived two
   months of heavy traffic and one full cycle flip.
2. **ROADMAP §0 is current.** [CODE-READ] "Where we are — the 0.5 'investigator's desk'
   cycle"; pyproject `0.5.0`; the 0.5.1 open items pointed at the gate; the versioned-sources
   section correctly marked SHIPPED in `0.4.0` with the working
   `FUTURE_DEVELOPMENTS.md` link.
3. **ARCHITECTURE is current.** [CODE-READ] Lanes model (`rss/crawl/markets/wiki/law`
   side by side, per-lane storage, Living sources tab); i18n table marks all 12 locales
   complete (translated, `0.4` cycle, not yet vouched).
4. **The legal Terms of Use carry the corrected maturity claim.** [CODE-READ] CGU §4.2
   reads "(`0.x`, alpha)" in the French authoritative text and the English spot-check.
5. **QUICKSTART and ETHICS status banners read "alpha"** with `v0.5.0` [CODE-READ]
   (but see E1/E2/E3 for the exceptions).
6. **USER_MANUAL covers the 0.4/0.5 surfaces**: mentions of Observatory (7), Climate (16),
   Living sources (10), Explore (22) and the simple view (5) [CODE-READ]; the §5.2
   env-var honesty note ("an audit counted ~259") is intact and correctly scoped as an
   audit result.
7. **docs/README's roster is complete**: all 30 top-level `docs/*.md` are named [CODE-READ];
   the new `docs/i18n/` translated-docs tree is described there; `RELEASE_0.5_GATE.md`
   is correctly introduced as "the current cycle's board".
8. **Route registry per UI invariant #35 exists and is classed** [CODE-READ]:
   `configs/routes_without_ui.tsv` with 105 `internal` and 36 `feature` rows, each with
   a reason (the zero-slack feature ceiling itself is test-enforced, not re-measured here).
9. **Exactly 12 locale files** in `src/static/locales/` [CODE-READ]. The per-locale key
   count could not be re-measured in this environment (the file exceeds the API reader's
   display limit) — ARCHITECTURE's "6,991 keys each" is explicitly scoped to Phase 1b
   (`0.4.0`), so no stale-count claim was found; completeness is CI-enforced
   (`i18n_report.py --min 100`).
10. **The v0.5.0 tag mechanics are told consistently** by `RELEASE_0.5_GATE.md` and
    `CLAUDE.md` [CODE-READ]: gate closed on `eea913e7a` (2026-10-26), tag pushed on
    `8cbb54ef4`, the 2026-11-02 merge of #1701, 227 first-parent merges later; the
    commit's API date is **2026-11-02T07:32:21Z** [MEASURED].
11. **HISTORY TOC: 8 of 12 anchors resolve** [ARITHMETIC, github-slugger]; the four that
    do not are finding E4.
12. **PR #1338's content is on `main`** [CODE-READ]: the CHANGES header sentence, the
    AUDIT_TRAIL audits 13–16 backfill, the CONTRIBUTING rule, the CGU fix, the ROADMAP
    rewrite and the ledger fragment
    (`shipped.d/2026-10-08-docs-consistency-sweep.csv`) are all present verbatim; the
    PR is closed.

## 2. Findings

### E1 · P2 · ETHICS still calls the software "pre-alpha" in one place — now in four languages

[CODE-READ] The English original's GPLv3-freedoms paragraph reads: "the software is a
working, tested **pre-alpha** — these apply now)", twenty lines under its own status
banner "the software is a working, tested **alpha** (`v0.5.0`)". The same sentence
survives translated: `docs/i18n/de/ETHICS.md` ("eine funktionierende, getestete
**Pre-Alpha**"), `docs/i18n/zh/ETHICS.md` ("pre-alpha 版"), `docs/i18n/hi/ETHICS.md`
("परीक्षित pre-alpha है"). Root cause: the 2026-10-08 sweep fixed the banner instance
of ETHICS (+3/-2) and missed the license-freedoms instance; the `docs/i18n/` tree (new
since) inherited it. **Fix:** one word per file (en, de, zh, hi; the other eight locales'
ETHICS do not carry the phrase [CODE-READ, code search]).

### E2 · P2 · The ETHICS banner's re-check date cannot have cited v0.5.0

[CODE-READ] "Status (re-checked **2026-10-08**): the software is a working, tested
**alpha** (`v0.5.0` — …)". `v0.5.0` was set on 2026-10-26 (CHANGES heading) and the tag
went on the 2026-11-02 merge; a re-check dated 2026-10-08 cannot cite it. The version
reference was evidently bumped later without moving the re-check date. **Fix:** move the
re-check date to the bump (and mirror in the translations that carry the banner).

### E3 · P2 · QUICKSTART gives v0.5.0 the wrong tag date

[CODE-READ] `docs/QUICKSTART.md`: "`v0.5.0`, the `0.5` investigator's-desk cycle,
**tagged 2026-10-26**". 2026-10-26 is the version-set date (and the day the gate closed
on `eea913e7a`); the tag was pushed on `8cbb54ef4`, 2026-11-02 [MEASURED]. The same
conflation the CONTRIBUTING rule warns about ("a changelog heading's date and its tag
date can differ") — applied in reverse. **Fix:** "version set 2026-10-26, tagged
2026-11-02" (or drop the date).

### E4 · P2 · HISTORY TOC: four anchors over-corrected by the 2026-10-08 sweep

[ARITHMETIC] GitHub's slugger keeps hyphens and turns each space into one, so a heading
with a literal " - " (hyphen-minus) slugs to **three** hyphens; the 2026-10-08 repair
applied the em-dash rule (two hyphens) to these four hyphen-minus headings, so the links
it "fixed" are still broken (the other seven anchors it repaired were em-dash/& cases and
are correct). Correct targets [CODE-READ headings + ARITHMETIC]:

- `#phase-1-recursive-codebase-mapping---002_qubes-branch`
- `#phase-2-dependency--link-verification---002_qubes-branch`
- `#open-omniscience---complete-optimization-summary`
- `#open-omniscience---medium-priority-optimization-summary-p2-tasks`

This audit records plainly that the error was introduced by the earlier sweep (PR #1338);
the slug rule is stated so the next session does not re-derive it from scratch.

### E5 · P2 · AUDIT_TRAIL has not been appended since 2026-09-24 while audit runs continued

[CODE-READ] The trail's newest entry is 2026-09-24 (audit 16); `docs/audit/` holds ~60
dated run artifacts from 2026-09-25 through 2026-11-21 (click-throughs, sweeps, walks:
`a11y-sweep-2026-11-20`, `row-i-csp-sweep-2026-10-06`, `map-marker-titles-r268-2026-11-21`,
…). The practice moved: audit runs are now recorded as `shipped.d` rows with area
`audit` (e.g. `2026-11-20-audit-a11y-accessibility-sweep…csv`). No ruling amends the
trail's charter ("Append-only ledger of audit runs … Each entry: date, commit, scope,
headline findings, and a pointer to the full log") — `RULINGS_INDEX.md` carries no
AUDIT_TRAIL entry [CODE-READ]. **Fix (either):** backfill the trail for the Oct–Nov runs
from the shipped rows, or amend its header to state the superseded-by practice with the
ruling that chose it. This entry itself follows the charter as written.

## 3. Observations (P3)

- **O1 · The ledger fold did not run at the v0.5.0 release.** [CODE-READ/MEASURED]
  `docs/ledger/shipped.d/` holds 1,000 fragment files, the oldest dated 2026-09-29
  (i.e. the last fold ran at the 0.4.0 tag), and `shipped.csv` measures 2,153,330 bytes
  (connector metadata). CLAUDE.md (5a) says `ledger_shipped.py fold` "merges them at a
  release"; the v0.5.0 tag (2026-11-02) passed without one. If deferring the fold to the
  next release was a choice, it is unrecorded; otherwise run it.
- **O2 · The French CONTRIBUTING carries a verbatim-English block.** [CODE-READ] The
  maturity-ladder code block inside `docs/i18n/fr/CONTRIBUTING.md` is English prose
  ("the first, un-public pre-alpha iterations…"). If untranslated code blocks are the
  translation lane's convention, ignore; if not, the lane should know. (Not checked in
  the other ten locales — an honest limit of this pass.)
- **O3 · Measurement limits of this session, recorded.** No local checkout (sandbox
  egress blocked): `planned.py`, `lessons.py`, `i18n_report.py`, the ledger checks and
  `pytest` did not run; the shipped.csv row count and the per-locale key count exceed
  the API reader's display limit and were not re-measured; CI green at base is asserted
  by the repo's workflow, not re-verified here.

## 4. Open questions for the maintainer (no ruling recorded either way)

1. E5: backfill `AUDIT_TRAIL.md` or amend its charter?
2. O1: was the fold deliberately deferred past the v0.5.0 tag?
3. O2: are untranslated code blocks inside translated docs the convention?

## 5. Suggested follow-ups (separate PRs, none opened here)

1. E1+E2: the four ETHICS files' maturity word + the banner re-check date.
2. E3: the QUICKSTART tag date.
3. E4: the four HISTORY anchors (slugs listed above — do not re-derive).
4. E5/O1: whichever of backfill-or-amend and fold-or-record the maintainer picks.
