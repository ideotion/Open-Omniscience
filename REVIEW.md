# Review guidance for Claude Code reviews

Read by `/code-review` and Claude Code Review on this repository. `CLAUDE.md` is the constitution: a change that breaks
one of its non-negotiables or UI invariants is a finding, whatever else the change does well. Cite the rule.

## Report, most severe first

1. **Egress and consent.** Every outbound call goes through the single fetch path (`EthicalFetcher`), is gated by the
   kill switch, the airplane socket guard and the connect-time SSRF guard, and passes `ensureOnline` / `consent: true`.
   That includes any estimate, preview or validation that runs before the action (invariant #14e). A new default egress, or a
   gate that fails open, is the most severe finding.
2. **Keys, passphrases and secrets.** Never written to disk, logs, argv, diagnostics, backups, exceptions or the UI.
   Error text is scrubbed. Masking rules R734/R736 apply to reports, field data and logs.
3. **Erase, deletion, backup and restore.** What the code tells the user ("overwritten", "encrypted", "destroyed",
   "complete") must be backed by evidence it actually holds (R815, R820, R821, R823, R828, R891, R892). Partial says
   partial; unknown says "could not be determined". No link following.
4. **Published accuracy.** No composite scores, no fabricated zeros or estimates. Every signal carries method, caveat
   and n. Data dates are the data's own. Speed or size figures state the store's condition (R886).
5. **Cross-platform correctness.** Windows: text-mode descriptors, missing `O_BINARY`, path length, sharing
   violations, detached processes. macOS and Linux: fcntl locks dropped by a Python open-and-close of a live store
   (R789), fsync on read-only handles.
6. **Tests.** A test that would still pass if the fix were reverted. A test asserting positive facts against the shared
   `src.api.main.app` singleton's routes. A skipped or loosened test.
7. **i18n.** A new user-facing string missing from any of the 12 locales, or a caveat hidden behind a toggle in the full
   UI.
8. **Ledger.** Shipped work recorded as a new file under `docs/ledger/shipped.d/` with `PR #<n>` (never "PR pending");
   nothing appended to `shipped.csv`, `LESSONS.md` or `SHIPPED_LOG.md`; a new ruling has both its `RULINGS_INDEX.md`
   line and its `OPEN_QUEUE.md` entry; no ratchet ceiling moved by hand.

## Do not report

- Style that ruff already enforces, or the ruff ratchet count.
- Prose wording in `docs/ledger/` beyond the facts it records.
- Rulings themselves. A ruling is a decision. Report code that departs from it, not disagreement with it.
