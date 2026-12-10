# The import/export run journal

*What it records, where it lives, and how to send it back.*

## Why

Field night 2026-07-31. A 686,896-article import sat on `15/19 ·
3000/686896` for seven hours. Answering *"is it stuck or is it slow?"* took
manual `ps` sampling by hand, over several rounds — and the first verdict was
wrong. When the run was finally killed it left **no report at all**: import #14
does not exist.

Not because the import path is uninstrumented. It is well instrumented, and
every number it produces is correct. They are all held **in memory** and written
**once, at the end, on the success path** — so a run that never reaches its end
leaves nothing behind.

The journal is the missing sink. It writes while the run is in flight.

## It is on by default, everywhere

Nothing to enable, no button, and no path is special. Every long-running import
or export opens a journal for itself:

| kind | prefix | what it covers |
|---|---|---|
| `import` | `imp-` | volume+parity restore (incl. every import-queue item), and the single-shot REST commit |
| `export` | `exp-` | volume+parity backup |
| `folder-export` | `fex-` | large-data folder backup (wiki dumps, OSM regions, model blobs) |
| `folder-import` | `fim-` | large-data folder restore |
| `verify` | `vfy-` | folder-backup verification (a full read of the whole set) |
| `newsletter-import` | `nim-` | `.eml` folder import |

Each **queue item is its own run** — eight ten-hour imports under one id would
wrap the heartbeat ring and lose the early hours of all but the last.

A journal with exceptions is one you have to remember the shape of, which is the
same failure as not having one. A test lists these workers by hand, so a new
long-running import/export path has to add itself and notice why.

`OO_RUN_JOURNAL=0` turns it off. The escape hatch is the thing you have to ask
for, not the recording — a flight recorder you must remember to arm is off
precisely on the flight worth recording.

## Where it lives

```
<data_dir>/run_logs/
  imp-20260731T041200Z-a1b2c3.jsonl        milestones — append-only, fsync'd, never trimmed
  imp-20260731T041200Z-a1b2c3.beat.jsonl   heartbeat  — newest-wins ring (~24 h at 15 s)
```

Two files rather than one, for one reason: milestones must never be trimmed
away, heartbeats must be. One file means either an unbounded log or a ring that
eventually eats the `run_begin` line.

## How to send it

It rides the existing one-button download: **Settings → Diagnostics → Diagnostics**, as ONE
member, `run-journal.json` (it was two files until 2026-10-06, `run-journal.json` and
`run-journal-raw.json`; the manifest's `merged.replaces` says so) —

- the summary for each run, at the top: stages and their seconds, outcome, the
  knobs it resolved, errors, the last heartbeat.
- `raw` — the raw lines behind that, bounded to the newest few runs. The summary
  is the answer; this is the evidence, and a stall is a *shape* across hundreds
  of beats (swap climbing while CPU flatlines, the write gate held with waiters
  piling up) that no summary substitutes for.

Both pass through the Field data projection (row 831, `field_import.projected`, an
allowlist): numbers, booleans, run ids, times, event kinds, stage and merge-step names,
outcomes, one-word causes, error classes, enum-like knob words and the OS family stay.
The texts diagnosis leans on (an error's message, a reason, a beat's SQL label, what a
beat could not measure) stay through a VOCABULARY MASK (`src/monitoring/vocab_mask.py`,
also applied to `merge-diag.json`'s statements): the text is NFKC-normalised with NUL
and invisible characters removed, and a token (Unicode letters included) survives only
as a number of at most six digits (a unit such as `30.0s` allowed), a word of the app's
own vocabulary (the identifiers of the backup, database, monitoring, safety and
scheduler code and the diagnostics package, split into their parts, and the literals
they raise, log, journal or send to the database; never data tables or UI text), a
fixed OS/SQLite/Python error phrase, or an app thread name (a fixed name whole, a name
built from a request as its prefix only: `oo-dump-<x>`). Anything quoted, any path,
address or host, and everything after a secret-ish word become `<x>`. So does a run of
numbers whose digits total more than six (a phone or card number split by spaces),
a word carrying a combining mark, a symbol or emoji, and any word of the user's own
labels, folders and file names (from the journals' begin lines and the import queue),
even when it is also an app word; that last rule never touches SQL or a merge step's
label. Row 835: the quoted name right after `holder=` (the write gate's refusal) is kept
when it is any name the source gives a thread it starts (`import-queue`, a pool's
`oo-collect_0`, a built one as `bgjob-<x>`); the names this adds are kept nowhere else
(the `oo-` names and prefixes above stay kept wherever they stand). Every span is
computed on the text it is applied to, never on a lowered copy. A thread name is `<x>` when
every word of it is a word of a label, folder or file name (a backup labelled
`oo-wiki-drain`), and a fixed phrase keeps its wording only when none of its words is
one (with a backup labelled "my database", `database is locked` reads `<x> is locked`).
The deny-list still masks a label's words inside the app's own sentences: the finished
text does not say which words the app wrote. A traceback is reduced to
`module:function:line` frames and its masked last line. Other strings (a backup's
label, its folder, file names, titles, CPU model, host and kernel) are withheld (null)
and counted in the member's `withheld`. A private word that is also an app word (a label
made of ordinary words) survives as that word, unless its writer said it is a value
(next paragraph). The archive is a file the user may share;
the journals themselves stay whole in the data folder's `run_logs/` for a local read.

Row 850, a sentence and its values apart. A writer builds a message with
`sentence.said("... {target} ...", target=folder)` (`src/monitoring/sentence.py`) instead
of an f-string. The text is the same and is written to the journal as before; beside it
the journal writes where each value stands (`msg_values` beside `msg`, `reason_values`
beside `reason`, pairs of positions). The mask writes `<x>` for whatever stands at a
value, without reading it, and for any unit that holds part of one (a quoted span, a
fixed phrase, a token). A number, `None`, and a value the writer marks `judged(...)`
(an operating system's error text, a thread's name, a size with its unit, a constant of
the source) are not marked: the mask reads them by the rules above, as it read the whole
text before. The positions never leave the machine: the zip's projection uses them and
drops them, and the Field data file drops them. A text with no positions, or with
positions that do not fit it, is read as before, so a value is never kept for a missing
position. Converted (150 `said` calls, 139 of them in a raise): the write gate's refusal,
the import queue's discard and refusal reasons, the 129 raise sites of `src/backup`,
`database/connect.py` and `database/writer.py` that were written as an f-string inside
the raise, ten more there that joined a list with `+` or handed on a bare name, and the
helpers `volumes.member_in_use` and `country_form.unfinished_message` (the safety copy's
path); an exception's values travel through `secret_scrub.record_text`. Not converted,
and still read as one text: (1) 146 raise sites in 38 files of database, ingest,
monitoring, safety and scheduler, listed with their counts in
`tests/test_row850_journal_values_apart.py` (`_INTERPOLATED_RAISES_LEFT`); that list is
what a reading of the source sees: an f-string, `%`, `.format` or `+` in the raise, or in
a variable of the same scope; (2) what that reading does not see: a message built by a
helper function or handed on from elsewhere; the 62 such raise sites of the converted
files are counted in `_HANDED_ON_RAISES` (constants, `record_text(exc)`, and helpers such
as `_barrier_refusal`, `_swap_refusal`, `_stopped_before_step`), and the other packages
are not counted; (3) every text the app does not write (an operating system's or a
library's error). The vocabulary gains this change's 28 identifiers; each is a snake_case
name made of words it already held, which the mask already wrote as itself, and none
starts with an underscore (such a name was masked before and would be shown). Not changed: the
deny-list still masks a label's words inside the app's own sentences.

## What a heartbeat carries

Every 15 s, and none of it touches the database:

| field | what it answers |
|---|---|
| `cpu_s`, `d_cpu_s` | cumulative process CPU, and the delta since the last beat |
| `kids`, `kids_cpu_s`, `d_kids_cpu_s` | the same for the pool's worker processes — **the field that actually settles "stuck or slow?" during the re-index**, because a healthy parent is idle there too |
| `rss_mb`, `kids_rss_mb_upper` | parent RSS, and the children's sum (an upper bound — forked workers share pages) |
| `mem_avail_mb`, `swap_used_mb`, `disk_free_mb` | the system-level readings that needed a `/proc/meminfo` paste before |
| `wal_mb` | WAL growth during the merge |
| `gate` | write gate: held, waiters, max wait |
| `phase`, `counter`, `done`, `total`, `d_done`, `moving` | progress — see below |
| `d_prog_seq` | how many times progress was published since the last beat (a liveness signal that exists in *every* phase) |
| `bc_ms` | what the beat itself cost. Measured, not assumed — and above a threshold the child walk turns itself off and says so |

## What it refuses to say

**`moving` is emitted only when the active phase owns a real progress counter
and two consecutive beats both read it.** `prepare_staged` is 54 % of a large
import and publishes a phase and nothing else; a rule of "no movement in the
counter means stuck" would print `moving: false` for ninety minutes of perfectly
healthy work — a fabricated stall verdict in the exact field built to answer
"stuck?". When there is no counter the beat says `counter:
"none-in-this-phase"` and stays quiet about movement.

**An unmeasurable field is omitted, with its reason in `unmeasured`.** Never
zeroed. `kids_n: 0` reads as *"no worker processes"* — the exact inverse of what
an `AccessDenied` on a hardened kernel means.

**A run with no `run_end` line is reported as `incomplete`, not as a crash.** A
journal muted mid-run by a full disk leaves the identical signature, and the two
are not distinguishable from the file. At the next boot such a run is marked
with a `promoted` event — deliberately *not* a synthesised `run_end`, because
overloading the token whose absence is the evidence would spend that evidence on
the first restart.

**A rate needs two samples and a non-zero window**, or it is absent with the
reason — never `0.0`. Spans anchor on the **last observed beat**, so a
forty-minute stall on a machine that was then switched off does not read as
three days.

**An interrupted run's report never headlines a success.** The plan is computed
before the commit point, so an aborted run carries one; printing it unconditionally
put *"**686,896 new articles**"* at the top of a run that committed nothing. The
outcome now comes first, and the plan appears under a heading that says it is
what the run *would* have merged.

## Safety

The journal must never break, block, or deadlock the run it observes.

- Every write is wrapped; the first failure disables that stream for the rest of
  the run. A resilience sidecar that can abort a hard-won ten-hour import is
  worse than no sidecar. If that happens, the closing line says
  `journal_truncated: true`, so a run that *did* finish is not later mistaken
  for a killed one.
- Milestones and heartbeats have separate handles and separate locks: a blocked
  write on one cannot stall the other.
- `os.register_at_fork` quiesces both locks across a fork and disables the
  journal in the child, and the PID guard is checked **before** the lock. The
  re-index forks a process pool; a child blocking on an inherited lock with no
  owner alive to release it is precisely the deadlock of 2026-07-31, and it
  would be a poor joke to reintroduce it via the journal built to diagnose it.
- The heartbeat never opens a database connection.
- `progress()` sits on a ~700,000-call path and is two attribute stores: no
  lock, no clock read, no allocation, no I/O.
- Milestones fired while the write gate is held (the fourteen merge steps, the
  export's freeze window) flush without `fsync`. On the failing disk this system
  exists to diagnose, an `fsync` can block for seconds — and every other writer
  would feel it.

## What it found, the first time out

Field 2026-08-03, an import of a ~35–42 GB backup into a 2.49 GB corpus on an
8.3 GB machine. Two runs died in **merge step 3 of 19 (`articles`)**; the long
one ran 15.9 hours inside that one step. The journal answered it from the
artefact alone, in minutes:

- `died_in_stage: "merge"`, `merge_step 2/19`, unchanged for the whole run.
- `cpu_s` accruing continuously to 33,925 s → **not deadlocked, just slow**.
- `d_cpu_s` decaying from ~14 s to ~5 s per 15 s beat → and getting slower.
- `rss_mb` 6.4 GB, `mem_avail_mb` down to 212 MB, `swap_used_mb` pinned at its
  1024 MB ceiling from minute 55.

The cause was the import's own page-cache budget, which scaled *up* with RAM on
the belief that an open transaction pins its dirty pages. It does not — SQLite
spills them as the cache fills — so the rule handed the most memory to the
machines least able to pay. Fixed 2026-08-03; the journal is what made it
findable.

Three things came out of that run and are now recorded here:

- `import_scale` — the staged size, the machine's RAM, the ratio and the free
  disk, written **before** the 46-minute `quick_check`. Every number needed to
  see the mismatch coming was on disk at run start and none of it was recorded.
- `merge_step_tick` — elapsed seconds inside a running step. Liveness, never a
  percentage: it comes from a VM-operation counter, which bears no honest
  relation to rows remaining.
- Stop now lands **inside** a step. It used to be read only between the 14 merge
  steps, so during the step that takes the time the button did nothing.

## What it still cannot tell you

- Whether a run with no `run_end` was killed or merely muted. Stated, not guessed.
- Anything about the *contents* of a killed import: no plan counts, no corpus
  delta, no re-index rates. Those are computed at the end, and that end never
  came. What a killed run leaves is which stage it died in, and the trajectory
  that led there.
- Per-child CPU on a machine that denies `/proc` access. The field is omitted
  with the reason rather than filled in.
- Where roughly 3–4 GB of that 6.4 GB RSS actually went. The page cache and the
  app's own baseline account for about half. The rest is **unexplained**, and is
  recorded here as unexplained rather than attributed to a plausible story; the
  `import_scale` facts now go into the journal up front so the next large run
  localises it instead of inviting another guess.
