# Contributing

Thanks for helping. The guiding principle is **honesty**: a feature must do what it
claims, or it doesn't ship. No fabricated outputs, no fake confidence scores, no
silent degradation — see [DESIGN.md](DESIGN.md) §3.

## Setup

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -e ".[analysis,dev]"
pytest -q          # full suite, a few minutes
```

`pyproject.toml` stays the single source of truth for dependencies (we install
latest-within-floors so CI catches upstream breakage early). For a **reproducible /
release install** there is a hash-pinned lock derived from it:

```bash
pip install -r requirements.lock          # exact, hash-verified core + analysis pins
# regenerate after a dependency change:
pip-compile --generate-hashes --extra analysis -o requirements.lock pyproject.toml
```

**This is wired into `./install.sh`, not just a command you run by hand.** The online
install path (`pip_install()`) uses `requirements.lock` automatically whenever it is
present, was generated for the Python you're running, and covers every component you
asked for (`OO_COMPONENTS`) — checked against the lock's own `pip-compile ... --extra=...`
header, never hand-maintained. When any of those don't hold (the lock is stale for your
Python, or asks for a component the lock wasn't generated with, or a pin fails to
resolve for this platform) it falls back to the ordinary floor-based `pip install -e
".[...]"` resolve, with a loud message saying why the audited path wasn't used —
`OO_USE_LOCK=0` opts out of the lock unconditionally. **As shipped, the lock only covers
`--extra analysis`**, while `install.sh`'s own default component set is
`analysis,compression,columnar` — so a default, unattended `./install.sh` run falls back
to the floor-based resolve today (compression/columnar aren't in the lock's coverage).
Run `OO_COMPONENTS=analysis ./install.sh` to exercise the audited path as it stands, or
widen the lock's coverage with `pip-compile --extra analysis --extra compression --extra
columnar ...` to make the default install path lock-based too.

The **offline/air-gapped bundle** (`scripts/build_offline_bundle.sh`, consumed by
`install.sh`'s `--no-index` offline path for the Qubes/Tails target) is **not yet
wired to the lock** — it still resolves fresh from `pyproject.toml`'s floors every time
it's built. That's a known, open gap, not an oversight: making the offline bundle
lock-based too (`pip download --require-hashes -r requirements.lock`, with the
`$SPEC`-based resolve kept as a fallback for whatever extras the lock doesn't cover) is
tracked as follow-up work.

## Workflow

- **Python 3.13**, single `pyproject.toml` (no requirements.txt).
- Lint/format with **ruff**; type-check with **mypy**: `make lint && make typecheck`.
- Every change ends green: `make check` (ruff + pytest). Add a behavioural test for
  new behaviour; fix or quarantine — don't leave half-working code in the import path.
- Commit in small, honest increments with messages that say *what and why*.
- Schema changes go through Alembic (`alembic revision --autogenerate`); CI runs
  `alembic check` to catch model/migration drift.

## The shipped ledger: one file per row

Do not append to `docs/ledger/shipped.csv`. GitHub's merge check ignores the file's
`merge=union` rule, so a row appended by every PR made every open PR conflict after every merge.
Add ONE new file instead:

    python scripts/ledger_shipped.py new --date 2026-09-30 --area tests --item "..." \
        --status "shipped (draft)" --refs "PR #1240" --key-paths "src/a.py; tests/b.py" --summary "..."

It writes `docs/ledger/shipped.d/<date>-<slug>.csv` (the ledger's header plus one row). No other PR
can conflict with a file it does not touch. `python scripts/ledger_shipped.py check` verifies every
fragment; the release notes and the repo-invariant tests read `shipped.csv` first and the fragments
after it. `ledger_shipped.py fold` appends the fragments to `shipped.csv` in binary and deletes
them; it is for the maintainer or a release, never for a feature PR. `refs` must be the real PR
number, not `PR pending` (a test fails on it).

## Lessons and shipped-log entries: one file each

The same convention covers the two big archives. A lesson is ONE file,
`docs/ledger/lessons.d/<date>-<slug>.md` (`python scripts/lessons.py --new SLUG`); a verbatim
shipped-log entry is ONE file, `docs/ledger/shipped_log.d/<date>-<slug>.md`
(`python scripts/ledger_fold.py new-log SLUG`). Never append to `LESSONS.md` or `SHIPPED_LOG.md`
and never edit `_LESSONS_LINE_CEILING`: every PR doing so conflicted every other one. A fragment
starts with `## <date> — title`, ends with a newline and is UTF-8 with LF line ends; a lesson (not a
shipped-log entry) has no second heading and stays under 200 lines (it bounds one entry's size); `python scripts/ledger_fold.py check` (and `tests/test_ledger_fragments.py`) validates it,
refuses `#NNNN` and `PR pending` placeholders, and `lessons.py <words>` searches the fragments too.
`ledger_fold.py fold` merges them into the archives at a release and is never for a feature PR.

## Locale files and merge conflicts

The 12 `src/static/locales/*.json` files are kept **sorted** (`_meta` first, then keys in code-point order), so two PRs that add strings insert at different places and merge cleanly. After adding strings, run `python scripts/locales_merge.py`; it sorts the files and checks them (`--check` only verifies; `tests/test_locales_merge.py` fails on unsorted or duplicated keys).

If `git merge origin/main` leaves conflict markers in locale files, run the same script: it keeps both sides of every hunk, sorts, and stops naming the key if both sides gave one key different text (a real contradiction to decide). `docs/ledger/shipped.csv` is `merge=union` in `.gitattributes`, which a local `git merge` honours but GitHub's web merge and update-branch button do not: merge main locally, then check for duplicate `(date, area, item)` rows.

## Standards

- Provenance everywhere: stored data carries source + timestamp + hash.
- Any number shown to a user must come from a real method with stated uncertainty
  (`src/analysis`), never a constant.
- Ingestion goes through the single ethical fetcher (robots fail-closed, rate-limited).
- Fabricated/dead code belongs in `quarantine/` (documented), not `src/`.

## Code of conduct

By participating you agree to abide by the [Code of Conduct](CODE_OF_CONDUCT.md)
(Contributor Covenant 2.1). Report concerns privately to open-omniscience@ideotion.com.

## License

Contributions are under **GPL-3.0-or-later** (see [LICENSE](../LICENSE)).

---

# Versioning policy

How the project is versioned — deliberately under-stated maturity.

**In this part:**
- [Versioning policy](#versioning-policy)


---

## Versioning policy

> **We deliberately under-state maturity. Honesty over hype.** It is better for a user
> to be pleasantly surprised than misled. The version number is a promise about
> *maturity*, and we keep that promise conservative.

### The single source of truth

The version lives in **one place: `pyproject.toml` (`[project] version`)**. Everything
else derives from it:

- The running app reads it from the installed package metadata
  (`importlib.metadata.version("open-omniscience")`) — so `/api/health`, the API
  `version=`, and the UI all report the *real* installed version automatically.
- No other code hardcodes a version literal. Tests assert against the package metadata,
  not a string (see `tests/test_api_search.py`).
- The repo-root `README.md` states the version once, in its header, and a CI guard asserts
  it matches the package (`tests/test_repo_invariants.py::test_readme_version_matches_package`).

**To bump the version, change `pyproject.toml` only**, update the README header to match
(the guard enforces this), then `pip install -e .` so the metadata refreshes.

**Tag `vX.Y.Z` only on a commit whose `pyproject.toml` already reads `X.Y.Z`.** The release
workflow (`.github/workflows/release.yml`) refuses any other tag before it builds anything, so
a tag cut ahead of its version bump publishes a release with no wheel, sdist or checksums. The
first `v0.4.0` was cut that way on 2026-09-28; the version was set afterwards and the tag moved
onto it (`docs/product/RELEASE_0.4_GATE.md` row G). **Moving a tag takes git:** GitHub's website
can neither delete nor move one, and a release published there reuses the existing tag without
starting the workflow. Without a local clone that can push, open a Codespace on `main` and run
`git fetch origin && git tag -f vX.Y.Z origin/main && git push -f origin vX.Y.Z`. Delete the GitHub
release first if the workflow should write the generated notes: it keeps an existing release's
notes and only adds the files and checksums.

### The maturity ladder (where we are, where we're going)

The software is young and still being proven, so it stays **below `1.0`**:

```
0.0.x  pre-alpha    the first, un-public pre-alpha iterations (0.0.4 .. 0.0.9).
0.x    alpha        ← we are here (0.7.2). Public, working, honestly-labelled — open
                     to feedback, but not yet consolidated (each cycle is still an
                     "honest about every limit, not finished" release, per the README
                     header — see it for the current cycle's exact status).
0.x    beta         once things consolidate (a deliberate, later maintainer call —
                     not implied by any particular `0.x` number crossing over from alpha).
1.0    release      an official, stable release.
```

We will **not** jump to a version number that implies more maturity than exists (e.g.
`0.2` is not "20% done" or "beta-adjacent" — it is the honest count of alpha cycles so
far). Each cycle is a small, real iteration — nothing more is claimed.

### Cycle ↔ version mapping

Development cycles (and their branches) are named after the version they produce, with the
leading zeros elided for brevity:

| Branch / cycle name | Package version |
|---|---|
| `0.04` | `0.0.4` |
| `0.05` | `0.0.5` |
| `0.06` | `0.0.6` |
| `0.07` | `0.0.7` |
| `0.08` | `0.0.8` |
| `0.09` | `0.0.9` |
| `0.1`  | `0.1.0` |  (the `0.09` cycle branch was renamed `0.09 → 0.1` at the alpha flip)
| `0.2`  | `0.2.0` |  (the `0.1` cycle branch was renamed `0.1 → 0.2` at the 0.2 flip)
| `main` | `0.2.0` → `0.3.0` → `0.4.0` → `0.5.0` → `0.6.0` → `0.7.0` → `0.7.1` → `0.7.2` |  (the `0.2` cycle branch was renamed `0.2 → main` on 2026-07-15 — the default branch is now permanently `main` and the branch name and version are independent; `v0.2.0` was tagged after the live-corpus scale validation, `v0.3.0` closed the measured-and-verified cycle, `v0.4.0` closed the living-sources cycle, `v0.5.0` the investigator's-desk cycle, `0.6.0` the elections-and-climate cycle (its `v0.6.0` tag the maintainer pushes on `a5dd03dd1`, the release line), and `main` now reads `0.7.2`, the medical-papers and subnational-law release, whose `v0.7.2` tag the maintainer pushes)

So "the `0.06` intelligence layer" means "the work that ships in `0.0.6`". When you read a
cycle shorthand like `0.05` in the docs, read it as `0.0.5`. PRs land on `main`, the current
cycle branch — not on any of the retired numbered branch names above.

**Since the first alpha (`0.1.0`), the mapping is `0.N` cycle ⇒ `v0.N.0`** — the `0.2`
cycle closed with `v0.2.0`, the `0.3` cycle with `v0.3.0`, the `0.4` cycle with `v0.4.0`, the `0.5` cycle with `v0.5.0`, the `0.6` cycle with `v0.6.0`, and the `0.7` cycle closes with `v0.7.0`
(the one exception is the consolidated `0.09` cycle, which produced `0.1.0`). A cycle is
named for the release that closes it — the release-gate files say so in their own words
(`RELEASE_0.4_GATE.md` is "the checkable inventory for closing the `0.4` cycle") — and a
version number may be *set* mid-cycle before the tag (e.g. `0.4.0` was set 2026-09-28,
for the tag to move onto; `0.5.0` was set on its flip PR on 2026-10-26 and tagged on a later commit, 2026-11-02, `0.6.0` was set on its flip PR on 2026-12-10 and its tag commit is a later one on its release line, and `0.7.0` was set on its flip PR on 2026-12-19), which is why a changelog heading's date and its tag date can
differ.

### Why this matters (the values link)

This project exists to help people see information honestly. A tool that over-states its
own maturity would contradict that at the root. Conservative versioning is the same
discipline as the rest of the codebase: **claim only what is real, and prove it.**

