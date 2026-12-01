# The maintainer's local workstation session: a handoff for other sessions

Written 2026-12-01 by the Claude Code session on the maintainer's own computer, at the maintainer's request,
so that sessions working from this repository (including the web project sessions on `claude/project-thread-*`
branches) know it exists and what it may and may not do. Nothing here names the machine or its paths.

## What it is

- The maintainer's **personal computer**, connected **directly to the open web with no protection** in front of it.
- A Claude Code session runs there against a clone of this repository. Separate sessions there share only files:
  this ledger, and a local memory that never leaves the machine.
- It holds the **raw field data**: the Diagnostics archives and Field data exports from the field instances, and
  the private working copy of the November 2026 field analysis (manual labels, private notes). Raw data **never**
  goes into this repository. Only aggregates and catalogue source names do, the rule the published report
  (`docs/field-analysis-2026-11/`, PR #2427) was written under.

## Standing rule R893 (maintainer, 2026-12-01)

> "Please note that this is a personal computer that connects directly to the open web. It is not protected.
> So running OOS on it should be only with my written consent, because it reaches unknown sources."

So, on that workstation:

1. **Anything that reaches a source needs the maintainer's written consent for that one run**: collection, fetches,
   probes, the Climate, Wikidata and EuroVoc commands, calibration runs that fetch, the launch scripts or `make run`
   on a real store. Consent for one run does not cover the next.
2. **Offline runs have a standing written consent** (given 2026-12-01): the app started on a COPY of a store or on a
   synthetic test store, with airplane mode engaged at boot and no collection started. Each such run is recorded
   (date, store, purpose) in that session's task notes.
3. **Offline work needs no consent**: reading the exports and archives already on disk, running analysis scripts
   over them, and running the test suite.
4. A session elsewhere **must not ask for or plan** a network run there as a routine step. Name the run and why it
   is needed, and leave the decision to the maintainer.

The number was first written R889 in this PR. R889 was already a coordinator ruling (row 590) that the repo's index did
not yet carry, so this ruling is R893. Recorded as `R893` in `docs/ledger/RULINGS_INDEX.md`, with its entry in `docs/ledger/OPEN_QUEUE.md` (2026-12-01).

## What other sessions can use it for

- Questions that need the **raw field data**: per-instance figures, per-source article samples, re-cuts of the
  November 2026 analysis. The maintainer passes the question to the local session, and the answer comes back as
  aggregates only.
- **Checking a fix against the field exports offline**: a read-back script run over saved exports, not over a
  live instance.

It is **not** a CI substitute and not an autonomous runner. It works only while the maintainer has it open.

## History so far (November 2026 field analysis)

| Local PR | What | Outcome |
|---|---|---|
| #2418 | The report | Superseded by #2427 (merged; four candidate outlets unnamed, R849) |
| #2419 | A failed feed fetch is recorded in `FeedFetchState` | Merged (R848) |
| #2420 | The candidate export leaves out the app's own channels | Superseded by #2440 (merged, row 455) |
| #2421 | 23 catalogue language corrections | Superseded by #2440 (merged, row 456) |

Open questions from that analysis are in `docs/field-analysis-2026-11/OPEN-QUESTIONS.md`.
