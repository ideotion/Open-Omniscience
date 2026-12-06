# Adversarial audit, edition 19: import, scraping and safety (2026-12-05)

**Target:** `ideotion/Open-Omniscience`, `main` @ `940a9896` (read via the GitHub API; same base as editions 11 and 18).
**Mode:** report-only. No code changed, no fixes applied. **Mandate:** a critical, adversarial pass over the app's
import, scraping and safety surfaces: attack each the way a hostile party would, and test the app's own
safety claims against the code rather than the docs. **Provenance tags** per audit 15: [MEASURED],
[CODE-READ], [ARITHMETIC], [HYPOTHESIS].

## 0. Method and session limits

- No local checkout was possible (the audit environment has no repo egress); every read went through the
  GitHub API. No live instance, browser, or attacker harness ran: nothing in this report was live-tested,
  and every wall-clock number quoted belongs to the repository's own prior measurements and is labeled as
  such. The attacks below were walked statically against current source: the claim tested is "this defense
  exists in the code as described", not "this defense was re-breached today". [CODE-READ]
- Coverage: the fetcher factory and `EthicalFetcher` (`src/safety/fetcher.py`, `src/ingest/__init__.py`),
  the connect-time SSRF guard, crawl defaults, mailbox TLS, the redirect/robots machinery, the import queue
  and artifact defaults (`src/backup/import_queue.py`, `src/api/backup_v2.py`, `src/ingest/import_job.py`),
  the planted-check, the panic/secure-erase/uninstall surface (`src/api/safety.py`, `_panic_precheck.py`),
  the cross-origin and Host-header guards, and the installer's supply chain. NOT covered this session:
  `src/safety/crypto_erase.py` (323 KB) and `src/backup/merge.py` (720 KB) were sampled by their entry
  points and preflight refusals, not read line-by-line; the TUI; tests.

## 1. Attacks that failed (verified defenses)

### 1.1 Scraping

1. **Robots is fail-closed and total.** An unreadable robots.txt refuses the fetch (`RobotsUnavailable`,
   cause recorded, exponential backoff capped at 24 h and stated as a deferral, never an exclusion);
   a disallowing one refuses per agent. Every redirect hop takes that host's lock, robots.txt and interval
   before it is requested; a same-host hop is robots-rechecked when its robots key or path changed; the
   empty-path query/fragment parser gap (`https://b.example?x` checked as `/?x`) is fixed in
   `_enforce_robots`. The robots fetch itself routes through the SSRF-guarded redirect method, closing the
   prior `allow_redirects=True` bypass. The crawl's "no bypass" claim is structural: one fetch path.
   [CODE-READ]
2. **DNS rebinding is defended at connect time.** `src/ingest/ssrf_guard.py` validates the address the
   socket actually reaches (the earlier name-resolution check was live-reproduced as bypassable on
   2026-09-07: two lookups, two answers, no error). IP pinning was explicitly rejected because its failure
   mode is silently weaker TLS verification, "fabricated security, which this project refuses". The guard
   fails closed. [CODE-READ; the bypass reproduction is the repo's own recorded measurement]
3. **Redirect whitelists are read twice.** `refuse_unlisted_host` parses every URL with urllib3 AND
   urlparse and both readings must pass: https-only, port 443 only, no user info, control characters
   refused (urllib3's dot-segment removal can hide a `..` behind one), `%` and backslash refused, host
   lists with leading-dot suffixes, and path prefixes for multi-tenant hosts. [CODE-READ]
4. **Bodies are bounded twice.** `max_bytes` (default 10 MiB) plus a wall-clock bound on reading one
   body (added 2026-09-10 after a live finding that the socket timeout bounds each `recv`, not the whole
   read). Host-state and robots caches are capped with eviction rules that keep politeness over the bound. [CODE-READ]
5. **Crawl budgets are hard-clamped.** `CrawlConfig.normalised()` clamps depth to 0-6 and pages to 1-500
   regardless of what a config asks; same-domain-only defaults True; one fetch per URL (body and links
   harvested from the same bytes). [CODE-READ]
6. **The mailbox pull verifies TLS certificates before any credential is sent** (`create_default_context`;
   certificate failure refuses before LOGIN; a plain port without STARTTLS never sees a password). The
   module documents that the stdlib's imaplib/poplib default verifies neither, and the floor was pinned
   after CodeQL flagged the build-dependent default (PR #1898). [CODE-READ]
7. **The kill switch is socket-level.** While airplane mode is on, no non-loopback packet can leave the
   process by any path (a missed call site, a third-party lib, a DNS prefetch); the local-AI clients run
   inside a loopback-only connect scope that refuses even the `localhost` lookup of another name. [CODE-READ]

### 1.2 Import

8. **Restore can only merge, never replace.** The replace-corpus endpoint was removed by ruling
   (2026-06-13); restoring goes exclusively through the merge engine, whose preflight refuses a
   half-migrated store, running writer jobs, and stages only after a memory check. The single-writer gate
   arbitrates imports against scrapes; the .eml import chunks 500 files at a time and resumes from a
   persisted cursor with content-hash dedup as the correctness net. [CODE-READ]
9. **Untrusted-by-default knobs are opt-in.** `allow_unverified` defaults False; `place_hf_models`
   requires an explicit True; the legacy restore path is documented as staying forever with its
   refusals intact. [CODE-READ]
10. **The app audits its own data folder.** `planted_check` reads the saved import reports and the data
    folder for what pre-0.6 restores wrote under names the app does not write, states its blind spots in
    the result, and changes nothing. The trust posture is stated in one line: "a backup is foreign input:
    anyone can sign one." [CODE-READ]
11. **Import-time screening exists.** The import job captures a once-per-logical-run baseline and screens
    only the articles the whole import added (never pre-existing ones), skipping honestly rather than
    guessing a baseline on failure. [CODE-READ]

### 1.3 Safety

12. **The no-auth loopback API is defended against the browser.** A cross-origin refusal middleware rejects
    any state-changing request whose Origin or Referer does not name THIS server on the same host AND the
    same effective port (a hostname-only check was already found insufficient: audit 0.5.0 A-001); a
    Host-header guard refuses any request whose Host is not a loopback name (the DNS-rebinding defense),
    including the reasoning that a single-label LLMNR/NetBIOS-answerable name must not be served either
    (audit 0.5.0 R226). CORS is locked to loopback origins with credentials never allowed. [CODE-READ]
13. **Destructive routes require confirm=true on top of the origin check**, and panic is two-phase by
    design: the salt-page crypto-erase completes first, the free-space overwrite is offered only after a
    panic in the same process and behind its own lock, and the app closes itself after a panic when the
    drive's key is still in memory. The CLI panic precheck runs before anything opens the data folder,
    asks for the literal word "wipe" unless --yes, and a drive plugged in while the question waits is left
    whole. [CODE-READ]
14. **The pip supply chain is hash-pinned end to end.** `requirements.lock` carries 1,861 sha256 hashes
    across 78 packages (`pip-compile --generate-hashes`); the installer refuses blind `curl | sh` for
    third-party software, reads prompts from the controlling terminal under `curl | bash`, never runs an
    unconfirmed `rm -rf`, and its download-size estimates are dated and labeled advisory. [CODE-READ]

## 2. Residual findings

### F1 (P3, wording against the project's own honesty bar)

`src/api/quarantine.py`'s module docstring says the quarantine stamp is written "REVERSIBLY (a flag,
never a delete -- an already-quarantined row's rows/keywords/provenance stay fully intact)", while the
same file's `/start` route describes the identical write as "a bulk hide with no reverse route" (the
confirm gate's own words). The two are reconcilable (the data is preserved; no route un-stamps it), but
"REVERSIBLY" invites the reading an undo exists, which the confirm text then denies. Against the
project's no-ambiguous-claims rule, one of the two wordings should change. [CODE-READ]

### F2 (P3, supply-chain seam, honestly documented but unstated in the docs read this session)

The one artifact the installer does not hash-verify is the app's own package: `--require-hashes` refuses
a local requirement outright, so the project install is a second, unguarded `pip --no-deps` call (the
comment in install.sh says exactly this). From a PyPI wheel this is fine; a local-path install trusts the
checkout it runs from. Whether SECURITY.md says so was not verified this session. [CODE-READ]

### F3 (open question, needs maintainer knowledge)

The Ollama runtime and model downloads (~1-2.7 GB, "downloaded separately" per the installer's own
estimate) have no visible checksum step in install.sh; where that download's integrity is handled needs
maintainer confirmation. [HYPOTHESIS]

### F4 (open question, needs a live instance)

What the UI tells the user `allow_unverified=True` skips was not verified this session; the queue code
defaults it to False, but the checkbox's wording was not read. [HYPOTHESIS]

## 3. Suggested follow-ups (not applied)

1. F1: align the quarantine wording (one word-change in one docstring or one confirm description).
2. F2: if SECURITY.md does not state the local-install trust posture, add the installer comment's own
   sentence to it.
3. F3/F4: answer from maintainer knowledge or a live instance; no code change expected unless the answer
   is "nowhere".

## 4. Session measurement limits

- Everything is [CODE-READ] through the GitHub API on `main` @ `940a9896`; no live test, no exploit
  reproduction, no timing taken this session.
- `src/safety/crypto_erase.py` and `src/backup/merge.py` were sampled by entry points, not read whole;
  a line-level audit of either is a separate session's work.
- The verdict of section 1 is "the defense exists as described in the code", which is the strongest claim
  a static pass can make; the project's own live reproductions (DNS rebinding, the robots redirect
  bypass, the socket-timeout body read) are quoted as its measurements, not re-taken.
