# Documentation index

The documentation is consolidated into a small set of complete guides. Start with the
one that matches what you need.

> **Planning lives in a few clearly-separated homes** (the map):
> **[ROADMAP.md](ROADMAP.md)** = the forward-looking board (what's next + status) ·
> **[../CLAUDE.md](../CLAUDE.md)** = the binding ruling ledger (source of truth), with its
> two companions **[ledger/LESSONS.md](ledger/LESSONS.md)** (reusable findings; read every
> session) and **[ledger/OPEN_QUEUE.md](ledger/OPEN_QUEUE.md)** (the live docket of pending
> rulings) · **[FUTURE_DEVELOPMENTS.md](FUTURE_DEVELOPMENTS.md)** = design intent (the *why*) ·
> **[product/SCALE_ROADMAP.md](product/SCALE_ROADMAP.md)** = the deep scale/stability detail ·
> **[ledger/](ledger/)** = what already shipped. Older/historical planning docs are under
> **[archive/](archive/)**.

## Use it
- **[QUICKSTART.md](QUICKSTART.md)** — install (Qubes + local dev) and the end-to-end loop.
  A French mirror lives at
  [`i18n/fr/QUICKSTART.md`](i18n/fr/QUICKSTART.md) (hand-reviewed seed of the
  `v0.0.7` text, dated 2026-06-10 — older than the English file; the English version is
  authoritative; improve it by pull request;
  [`i18n/`](i18n/) is where future translated docs land).
- **[OFFLINE_INSTALL.md](OFFLINE_INSTALL.md)** — installing on an **air-gapped** machine:
  build a dependency bundle on a connected computer, carry both across, double-click.
  Zero network, and nothing needs to pre-exist on the target.
- **[USER_MANUAL.md](USER_MANUAL.md)** — the complete guide: every tab, control, setting,
  workflow, env var and API area, **plus per-feature deep-dives** (Home briefing, source
  integrity & anti-amplification, shared annotations, insights, the world map &
  article date-tags, Wikipedia tracking, world-law tracking, markets, chain of custody).
- **[PRESENTATION_PUBLIC.md](archive/PRESENTATION_PUBLIC.md) *(archived)*** — a plain-language public
  presentation (français).

## Understand it
- **[DESIGN.md](DESIGN.md)** — what the app is and isn't (product synthesis), where each
  original "pillar" now lives, the GUI redesign reasoning, and the content-analysis strategy.
- **[ARCHITECTURE.md](ARCHITECTURE.md)** — the database & configuration, the HTTP API map
  (live reference: the schema at `/openapi.json`; Swagger at `/docs` only with `OO_API_DOCS=1`), and internationalisation.
- **[FUTURE_DEVELOPMENTS.md](FUTURE_DEVELOPMENTS.md)** — the persistent design memory (north
  star): design intent + rationale + open questions for the big features.
- **[research/](research/)** — committed reference material (not status) for two design
  tracks: statistical-data ingestion/diversified visualization, and keyword-engine
  optimization; verify-before-trust, per its own README.
- **[field-analysis-2026-11/](field-analysis-2026-11/)** — the November 2026 field data analysis (four
  running instances plus historical snapshots): aggregate findings and ranked recommendations, starting at
  its `SUMMARY.md`. A report, not status: each finding names the code PR or proposal it led to.

## Plan / track
- **[ROADMAP.md](ROADMAP.md)** — the single forward-looking board: current DB limitations,
  performance & scale (P0/P1), known bugs, and the feature backlog, each with a status.
- **[product/SCALE_ROADMAP.md](product/SCALE_ROADMAP.md)** — the deep scale/stability roadmap
  (the 0.2 cycle's P0/P1 acceptance detail).
- **[product/RELEASE_0.3_GATE.md](product/RELEASE_0.3_GATE.md)** — the board that closed
  the `0.3` cycle (closed 2026-09-27, `RC01` = a, on the `v0.3.0` pre-release of 2026-08-23): eight rows, per-row status against
  named artifacts, and an amendment log. **[product/RELEASE_0.4_GATE.md](product/RELEASE_0.4_GATE.md)** — the
  board that closed the `0.4` cycle with the `v0.4.0` tag (2026-09-28; its open rows stay open
  there), which `0.3` moved four required rows onto by ruling (rows 4 and 7b, the ~1M
  diagnostics bar, and row 5 as row W) —
  its carried rows are ruled, its proposed rows are marked as proposals.
  **[product/RELEASE_0.5_GATE.md](product/RELEASE_0.5_GATE.md)** is the **current cycle's
  board** (OPEN, written 2026-09-15 ahead of the `0.4` tag).
  **[product/RELEASE_0.2_GATE.md](product/RELEASE_0.2_GATE.md)** is the equivalent record for
  the tagged `v0.2.0`, reconstructed after the fact and marked as such.
- **[ledger/shipped.csv](ledger/shipped.csv)** + **[ledger/SHIPPED_LOG.md](ledger/SHIPPED_LOG.md)**
  — the index and verbatim log of shipped work (with reusable lessons).
- **[design/](design/)** — per-feature design-of-record specs.
- **[plans/](plans/)** — action plans written by a read-only reconnaissance pass for a *later*
  session to execute: verified current state with citations, scored candidates, and ordered
  work units. Nothing here has been built (a plan states its own unverified claims). The
  2026-09-06 folder is the whole-repository sweep — its
  [`00_INDEX.md`](plans/2026-09-06-repo-analysis/00_INDEX.md) maps every open item to one of
  twenty-three session prompts, and
  [`QUESTIONS_FOR_THE_MAINTAINER.md`](plans/2026-09-06-repo-analysis/QUESTIONS_FOR_THE_MAINTAINER.md)
  collects the decisions those prompts are gated on. The 2026-09-10 plan
  ([`2026-09-10_SOURCE_QUALIFICATION_THROUGHPUT.md`](plans/2026-09-10_SOURCE_QUALIFICATION_THROUGHPUT.md))
  is the source-qualification throughput analysis — why the curated catalog qualifies slowly, why junk
  articles still enter, and the rulings and slices that follow.
- **[process/](process/)** — the standing recursive-improvement-cycle protocol
  ([`IMPROVEMENT_CYCLE.md`](process/IMPROVEMENT_CYCLE.md)) plus sequencing drafts awaiting a
  maintainer decision (never executed on their own say-so), and [`LOCAL_WORKSTATION.md`](process/LOCAL_WORKSTATION.md): the maintainer's
  local session that holds the raw field data, and R893 (no app run there without written consent). Also the docket
  ([`DOCKET.md`](process/DOCKET.md): rows 1–629 from the web project's Plan, to 2026-12-02; rows 630–699 unused; rows from 700 from the local session), the 0.6.0 release lines
  ([`release-notes-0.6.0-lines.md`](process/release-notes-0.6.0-lines.md)) and the
  [`first-bump-list.md`](process/first-bump-list.md).

## Trust it
- **[ETHICS.md](ETHICS.md)** — the principles (Munich Charter), plus GPLv3 compliance and
  third-party notices/attributions.
- **[GOVERNANCE.md](GOVERNANCE.md)** — acceptable-use principles: what the tool is for, the
  lines it won't cross, and how it intends to stay trustworthy as it grows.
- **[legal/](legal/)** — the first-launch-gated legal documents (Terms, Usage Charter, Privacy
  Policy, Legal Notices — French original + all 12 UI-language translations), with a permanent,
  visible notice that they are drafted without professional legal review.
- **[SECURITY.md](SECURITY.md)** — threat model, the local-first security posture, and the
  application-security audit + hardening.
- **[audit/](audit/)** — the audit trail: the 0.0.9 full audit, the V0.1 and 0.3 transversal
  audits, a cumulative-integrity audit, an external bug-bounty-style audit, and a 100-agent
  systematic GUI test report — each read-only, with findings hand-re-verified before being
  recorded.
- **[testing/LEGAL_DECLINE_UNINSTALL_TEST.md](testing/LEGAL_DECLINE_UNINSTALL_TEST.md)** — the
  manual test procedure for the first-launch legal-decline → secure-uninstall path (confirms
  the data dir and signing keys are actually wiped).

## Contribute / history
- **[CONTRIBUTING.md](CONTRIBUTING.md)** — how to contribute, and the versioning policy
  (the cycle-branch ⇒ version convention, the maturity ladder, the single source of truth).
- **[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)** — the contributor conduct pledge.
- **[maintenance/EXTERNAL_DEPENDENCIES.md](maintenance/EXTERNAL_DEPENDENCIES.md)** — the
  canonical list + upgrade checklist for everything the project pins, vendors, or bundles from
  an outside source.
- **[CHANGES.md](CHANGES.md)** — the changelog.
- **[HISTORY.md](HISTORY.md)** — a consolidated archive of audits, the security proof
  trail, quality check-ups, the salvage map, and the early phase/optimization reports.
- **[QUALIFICATION.md](QUALIFICATION.md)** — the quarantine dry run and the read-only reports (samples,
  host mismatch, raw-ID source names, per-source repeated lines): how to run and read them.
- **[QUARANTINE_ARCHIVE.md](QUARANTINE_ARCHIVE.md)** — the permanent record of the removed
  six-pillar/fabricated-module tree (never wired into the running app; preserved on the
  `quarantine-archive` branch).
- **[archive/](archive/)** — historical planning docs (pre-0.2 roadmaps under
  `archive/roadmaps/`, spent autonomous-session briefs under
  [`archive/session-briefs/`](archive/session-briefs/), superseded release plans + gates under
  [`archive/releases/`](archive/releases/), closed field-test ledgers under
  [`archive/field-tests/`](archive/field-tests/), machine-readable audit findings, raw
  phase-report data, the public presentation).
