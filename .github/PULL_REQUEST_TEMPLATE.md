<!--
Thanks for contributing to Open Omniscience. The guiding principle is honesty:
a feature must do what it claims, or it doesn't ship (see docs/DESIGN.md §3).
-->

## Gates

<!-- R1095: checked by .github/workflows/pr-gates.yml (scripts/pr_gates.py) once the PR is ready.
Each row names the PR head SHA it covered (9+ lower-case hex characters, in the Head column).
The class comes from the touched paths: coordinator-class (restore, erase/wipe, keys/encryption,
consent, egress/network, schema/migrations, workflows) also needs "| Security 1 | ... | SHA |" and
"| Security 2 | ... | SHA |" rows. Add "Strings x12" when src/static/locales/ changes. A "Delta" row
naming R735, R814 or R1059 lets a row cover an earlier head when only the files that ruling allows
changed since. Keep this section ABOVE any code block or inline HTML, write cells in plain text, and
edit the body to re-check (re-running the job reuses the old body). Check locally with:
python3 scripts/pr_gates.py --head HEAD-SHA --base origin/main-SHA --body-file body.md -->

| Gate | Result | Head |
|---|---|---|
| Class | plain | |
| Dispatched CI | run RUN-ID | HEAD-SHA |
| Opus 1 | | HEAD-SHA |
| Opus 2 | | HEAD-SHA |

## What & why

<!-- What does this change do, and why? Link any related issue (#123). -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Documentation
- [ ] Refactor / internal
- [ ] Build / CI / tooling

## Checklist

- [ ] `make check` is green (ruff + pytest) on Python 3.13
- [ ] Added or updated tests for the changed behaviour
- [ ] Any number shown to a user comes from a real method with stated uncertainty (no constants, no fabricated scores)
- [ ] New outbound traffic (if any) goes through the single ethical fetcher (robots fail-closed, rate-limited)
- [ ] Schema changes go through Alembic (`alembic check` passes)
- [ ] New user-facing chrome strings are keyed in all 12 locales (`python scripts/i18n_report.py --min 100`)
- [ ] Docs updated where behaviour changed

## Notes for reviewers

<!-- Anything not verifiable in CI (e.g. browser/UI behaviour), screenshots, trade-offs. -->
