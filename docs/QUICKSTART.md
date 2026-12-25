# Quickstart — running the app

This is the **trustworthy core** (the app is an honest **alpha** — `0.7.1`, the
`0.7` medical-papers and subnational-law cycle, version set 2026-12-25; the latest tag is `v0.5.0`, 2026-11-02, until the
maintainer tags `v0.6.0`, `v0.7.0` and `v0.7.1`; the running app reports its exact version): add a source → ethically scrape it → store with provenance →
Boolean full-text search → export. Local-first, loopback only, no accounts.

---

## 0. The easy way — one command, then double-click to run

If you just want to use the app (no command-line knowledge needed afterwards):

**Linux / macOS** — in a terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/ideotion/Open-Omniscience/HEAD/scripts/bootstrap.sh | bash
```

**Windows 11** — in PowerShell. Download it, *then* run it:

```powershell
irm https://raw.githubusercontent.com/ideotion/Open-Omniscience/HEAD/install.ps1 -OutFile $env:TEMP\oo-install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File $env:TEMP\oo-install.ps1
```

Windows Defender may quarantine the file anyway — it is unsigned and new. That is a
false positive; [§C](#c-on-windows-11-powershell) explains exactly why, and gives you a
script-free path that nothing can eat.

Windows support is narrower than Linux and the difference is stated plainly in
[§C](#c-on-windows-11-powershell) — read it before relying on it.

> **Inspect before you trust.** Piping a script into your shell runs code on your
> machine. Both are deliberately small — read them first if you like
> ([scripts/bootstrap.sh](../scripts/bootstrap.sh), [install.ps1](../install.ps1)).
> They check for git + Python 3.13, clone this repo into `~/open-omniscience`
> (`%USERPROFILE%\Open-Omniscience` on Windows), and hand off to the in-repo
> installer. You can equally clone yourself and run `./install.sh` / `install.ps1`.

`install.sh` is **promptless** — there is **no component menu**. One command installs
the sensible default set:

| Installed by default | What you get |
|----------------------|--------------|
| **Core** *(always)* | scrape · store with provenance · Boolean search · export |
| **Analysis** | keywords · framing comparison · sentiment |
| **Compression** | faster on-disk storage of the corpus |

Local-LLM / Ollama setup is **not** part of the installer — it lives entirely in the
app's **Settings → AI** tab (see §E). Override the installed set with the
`OO_COMPONENTS="…"` env var (e.g. `OO_COMPONENTS="analysis,nlp"`); re-running
`./install.sh` is idempotent and only installs what's missing.

**It then auto-launches.** The installer creates an **Open Omniscience** launcher (apps
menu + Desktop) and opens the app in your browser. To start it again later:

- open your applications menu and search **Open Omniscience**, **or**
- double-click the **Open Omniscience** icon on your **Desktop**.

A small terminal window appears, the app starts, and your browser opens to
**http://127.0.0.1:8000**. **Close that window (or use the top-bar power / shutdown
button) to stop the app.** (On macOS the launcher is `Open Omniscience.command` on your
Desktop; on Windows it is a Desktop + Start-menu shortcut created by `install.ps1`.)

**First launch.** On a fresh install the app walks you through a short one-time setup
*before* the main UI: **choose your language → read and accept the legal terms**
(declining **uninstalls** the app, via typed confirmation) **→ create your corpus
passphrase**. The corpus is **encrypted at rest by default** (SQLCipher 4) and there is
**no recovery** for a lost passphrase (a lost passphrase costs re-collection time — the
corpus is rebuilt from the web). The app then boots **offline (airplane mode)**;
switching online passes **one consent popup** that names the action and shows your local
interface IPs before any request goes out.

Prefer the terminal? `cd ~/open-omniscience && ./scripts/launch.sh` does the same.

**Check or remove it later:**
```bash
./install.sh --check        # health report: Python, data dir, database, LLM, launcher
#   (same as: open-omniscience doctor)
./install.sh --uninstall    # remove the virtualenv + launcher; your data is kept
                            #   (it asks separately, defaulting to NO, before deleting data,
                            #   and only offers it for a folder the app does not share with you)
```

---

## A. On a Qubes OS Debian AppVM (the target)

Qubes resets an AppVM's root filesystem on every boot; only `/home` (and
`/usr/local`, `/rw`) persist. So system packages go in the **TemplateVM**, and the
app + virtualenv + database live under `/home` in the **AppVM**.

**1. In the TemplateVM (once):**
```bash
sudo ./install.sh --template      # installs python3.13, venv, git, sqlite3, ...
```
Shut the TemplateVM down, then **reboot the AppVM** so the packages are visible.

**2. In the AppVM (as your user, no sudo):**
```bash
./install.sh                      # promptless: Core + Analysis + Compression, then auto-launches
# Qubes AppVM (unattended, creates the launcher, no prompts): Core + Analysis + Compression
./install.sh --appvm
```

**3. Run it (binds to 127.0.0.1 only):**
Double-click the **Open Omniscience** launcher (apps menu / Desktop), or:
```bash
cd ~/open-omniscience && ./scripts/launch.sh    # starts the app + opens the browser
```
Open **http://127.0.0.1:8000** in the AppVM browser.

The server never listens off-loopback. To go fully offline after a run, detach the
AppVM's NetVM — the UI has no external dependencies and keeps working on stored data.

---

## B. Local dev run (any Linux with Python 3.13)

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -e ".[analysis,dev]"
pytest -q                          # full test suite
open-omniscience                   # serve at http://127.0.0.1:8000
```

Useful env vars: `OO_DATA_DIR` (where the SQLite DB + data live), `OO_HOST`/`OO_PORT`,
`OO_FETCH_MIN_INTERVAL` (per-host politeness delay, seconds), `OO_AUDIT_DIR` (the app's log folder, `audit/` in the
app's folder by default; the panic wipe
erases the app's log files there, and in the app's folder's own `audit/` too; in a git checkout, every file at the top
of that own `audit/`).

### On Tails

Debian/Ubuntu/Tails ship the stdlib `venv`/`ensurepip` in a **separate apt package**, so
`python3 -m venv` fails until it is installed. `install.sh` now installs it
**automatically** — on Tails that needs an **administration password** (set it at the
Welcome Screen; it is off by default) and a working **Tor connection** (apt downloads over
Tor). Opt out with `OO_NO_APT=1` if you prefer to run apt yourself.

Two honest caveats specific to Tails:

- **Python version.** Tails is Debian 12 → **Python 3.11**, but the app targets **3.13**.
  You must have a 3.13 interpreter available and point the installer at it
  (`OO_PYTHON=python3.13 ./install.sh`); 3.13 and its `python3.13-venv` package are **not**
  in Tails' default repositories.
- **Amnesia.** Anything apt-installed — and the whole `.venv` — is **lost on reboot** unless
  it lives on Persistent Storage: add the venv package via **Persistent Storage → Additional
  Software**, and keep the checkout + `OO_DATA_DIR` on the persistent volume.

### Upgrading an existing database

Fresh installs build the schema automatically (`init_db()`), and the database is
stamped at the current migration baseline. When a future release changes the
schema, upgrade an existing database with:
```bash
alembic upgrade head
```
`alembic check` reports whether the models and migrations are in sync (CI guards this).

---

## C. On Windows 11 (PowerShell)

**Honest support status — read this first.** On a pull request, the only Windows job is a **driver check**: it installs the SQLCipher driver (`sqlcipher3`) on `windows-latest` and opens an encrypted database with it, with no app install and no boot. The app install, the boot check and the test suite run on Windows only in the **nightly** Windows lane (six shards, up to two hours each; the slowest has taken 70 to 90 minutes) and when a maintainer dispatches CI with Windows switched on, or with a list of named test files that then run on one Windows job. Since docket row 776 a failing test there fails the run instead of reading green. **Nobody has clicked through the UI on Windows.** So: expect install and launch to work, treat everything past boot as less tested than Linux, and please report what breaks. Linux remains the release gate.

### 1. Install

Open **PowerShell** (no administrator rights needed unless Python itself has to be
installed). Download the installer, read it if you like, then run it:

```powershell
irm https://raw.githubusercontent.com/ideotion/Open-Omniscience/HEAD/install.ps1 -OutFile $env:TEMP\oo-install.ps1
notepad $env:TEMP\oo-install.ps1                                     # optional: see what you are about to run
powershell -NoProfile -ExecutionPolicy Bypass -File $env:TEMP\oo-install.ps1 -Extras analysis
```

It installs Git and Python 3.13 via `winget` only if they are missing, clones into
`%USERPROFILE%\Open-Omniscience`, builds a `.venv`, and verifies the result by
importing the real app. Drop the `-Extras` flag for the fuller default set, or see
[Installer options](#installer-options).

Already cloned? Run it in place — it detects its own checkout and skips cloning:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> **Why not a single `irm … | iex` line?** Because fetching remote code and executing
> it straight out of memory is the most common way Windows malware is delivered, so
> Defender scores that shape as hostile whatever the script contains. Writing the file
> down first is both less likely to be blocked and more honest — you can read the thing
> before it runs.

### 2. If Windows Defender quarantines the installer

It may delete `install.ps1` on sight. That is a **false positive**, and you should not
take our word for it — here is precisely why it happens, so you can judge:

- The file is **unsigned and new**, so Defender's cloud reputation has never seen it.
  Unknown + unsigned is on its own enough to trip the machine-learning heuristics; the
  detection name typically ends in `!ml`.
- Its **shape** is installer-shaped: it calls a package manager, re-reads `PATH` from
  the registry, writes Start-menu shortcuts, and its `-Uninstall` path deletes
  directories. Droppers do those same things. The classifier scores shape, not intent.

What it does *not* contain, and what you can check yourself in ~500 readable lines: no
`Invoke-Expression`, no encoded or obfuscated payload, no `WebClient`, no hidden
windows, and no download other than this repository.

Three ways forward, best first:

1. **Use the script-free path** — [Manual install](#manual-install-no-script) below.
   Same commands the installer runs, no file to quarantine. This always works.
2. **Report the false positive** to Microsoft at
   <https://www.microsoft.com/en-us/wdsi/filesubmission> (choose *Software developer*).
   It usually turns around in a day or two and fixes it for everyone who installs
   after you — not just for you.
3. **Exclude the folder** (Windows Security → Virus & threat protection → Manage
   settings → Exclusions). Know the trade before you do it: an exclusion stops
   Defender scanning that folder *entirely*, for everything, indefinitely — not just
   for this one file. Your machine, your call; we are not going to pretend it is free.

The honest fix on our side is code-signing, which we do not have yet.

### 3. Run it

The installer creates an **Open Omniscience** shortcut on your **Desktop** and in the
**Start menu**. Double-click it: a terminal window appears, and your browser opens at
**http://127.0.0.1:8000** once the app actually answers. Close that window (or use the
app's power button) to stop it.

From a terminal instead: `scripts\launch.cmd`.

### 4. First launch

Same one-time flow as every platform: **choose your language → read and accept the
legal terms → create your corpus passphrase**. The corpus is **encrypted at rest by
default** and there is **no recovery** for a lost passphrase. The app then boots
**offline (airplane mode)**; going online passes **one consent popup**.

### Installer options

| Flag | What it does |
|------|--------------|
| *(none)* | Core + `analysis,compression,columnar`, then verify and create launchers |
| `-Path <dir>` | Install somewhere other than `%USERPROFILE%\Open-Omniscience` |
| `-Extras "analysis"` | Choose the pip extras (`""` for core only) |
| `-Ref <branch>` | Clone a specific branch or tag |
| `-NoPython` | Never auto-install Git/Python; fail with instructions instead |
| `-NoLauncher` | Skip the Desktop / Start-menu shortcuts |
| `-Check` | Health report (same as `open-omniscience doctor`) |
| `-Uninstall` | Remove `.venv` + launchers; data kept unless you confirm twice at the keyboard |
| `-Yes` | Assume yes at prompts (unattended); never for deleting data |

Only `analysis` is proven on Windows by CI. If the fuller default set fails to
install, the script **falls back to `analysis` and says so** rather than failing
silently or pretending the extras arrived.

### Manual install (no script)

```powershell
# 1. Prerequisites -- skip either line if you already have it
winget install --id Git.Git -e --source winget
winget install --id Python.Python.3.13 -e --source winget --scope user

# 2. Find the interpreter. winget frequently installs Python WITHOUT adding it to
#    PATH, so `python` and `py` can still resolve to nothing on a freshly restarted
#    machine. This reads the record the installer itself writes (PEP 514) -- the same
#    one py.exe uses -- so it answers whatever PATH says:
Get-ChildItem 'HKCU:\SOFTWARE\Python','HKLM:\SOFTWARE\Python' -Recurse -ErrorAction SilentlyContinue |
  Where-Object PSChildName -eq 'InstallPath' |
  ForEach-Object { (Get-ItemProperty $_.PSPath).'(default)' }

$py = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"   # or whatever that printed

# 3. Clone
git clone --depth 1 https://github.com/ideotion/Open-Omniscience.git $HOME\Open-Omniscience
cd $HOME\Open-Omniscience

# 4. Virtual environment. Everything is called by full path on purpose: activating a
#    venv needs Activate.ps1, which the default execution policy blocks.
& $py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[analysis]"

# 5. Verify -- the exact check CI's Windows lane runs
.\.venv\Scripts\python.exe -c "from src.api.main import app; print(sum(1 for _ in app.routes))"

# 6. Run
.\.venv\Scripts\open-omniscience.exe
```

### Windows-specific notes

- **Execution policy.** The default policy blocks `.\.venv\Scripts\Activate.ps1`.
  Nothing here needs it: call `.venv\Scripts\python.exe` by path and the whole problem
  disappears. `-ExecutionPolicy Bypass` on the command line covers the installer itself.
- **The `python` that opens the Microsoft Store.** A fresh Windows 11 ships an
  execution-alias stub named `python.exe` that launches the Store instead of running
  code. The installer ignores it (a stub prints no version) and uses the `py -3.13`
  launcher. If you install manually, prefer `py -3.13` over `python`.
- **Where your data lives.** Because this is a source checkout, the corpus, signing
  keys and settings go in **`<repo>\data`** — not `%APPDATA%`. Set `OO_DATA_DIR` to put
  them on another drive.
- **Folder permissions.** On Linux the data directory is locked to your user
  (`chmod 0700`); that call is a no-op on Windows, so the folder inherits ordinary
  Windows ACLs. On a shared PC, restrict `<repo>\data` yourself. The corpus database
  itself is still encrypted at rest either way.
- **SmartScreen / Defender.** Nothing here is code-signed, so Windows treats all of it
  as unknown: SmartScreen may warn on the launcher, and Defender may quarantine
  `install.ps1` outright — see
  [§2](#2-if-windows-defender-quarantines-the-installer) for what that is and what to
  do about it. Real-time scanning also slows the first `pip install` noticeably.
- **Port.** Set `OO_PORT` before launching to move off 8000; `scripts\launch.cmd`
  honours it.
- **Architecture (x64 / ARM64 / 32-bit).** Detected and handled by the installer; here
  is what it is deciding. What governs whether `pip install` succeeds is not the
  machine but which wheels exist for the *interpreter's* platform. Measured against
  PyPI on 2026-08-23, for CPython 3.13, across this project's whole dependency set:

  | interpreter | wheels |
  |---|---|
  | `win-amd64` | **every dependency.** The only complete architecture. |
  | `win-arm64` | all but three — `cryptography` (core), `httptools` (core, via `uvicorn[standard]`) and `statsmodels` (`analysis`) |
  | `win32` | `cryptography` publishes none at all |

  Windows on ARM runs x64 binaries transparently, so an **x64 interpreter is the right
  answer on ARM64 too** — not a compromise, the complete set. `install.ps1` therefore
  prefers `win-amd64` everywhere and will obtain one if the machine hasn't got one:
  winget with the architecture named, then winget in user scope, then the Python
  Software Foundation's self-contained x64 CPython from nuget.org — verified against
  the SHA-512 nuget attests for it, unpacked into
  `%LOCALAPPDATA%\Open-Omniscience\python-x64`, needing no elevation, no PATH change
  and no registry entry. It sits **outside** the checkout on purpose: it is a machine
  resource, so it survives deleting the app folder (the `.venv` built on it would
  otherwise break) and a second `-Path` checkout reuses it. `-Uninstall` leaves it and names it. A hash mismatch, or a
  version nuget attests no hash for, **refuses**.

  If every rung fails you get a stop with the one-download fix, not a twenty-minute
  Rust build that ends in `linker link.exe not found`.

  An existing `.venv` is **probed, not just found**: it keeps the version and wheel
  platform of whatever interpreter built it, so one left by an earlier run on a
  different Python is replaced rather than reused — otherwise everything above is
  silently undone at the last step. A matching one is reused untouched. Re-running the
  installer is therefore the fix for a half-finished install; nothing needs deleting by
  hand.

  - **Why a native ARM64 install is not auto-enabled.** It would need `cryptography`
    pinned to 46.0.0–46.0.3, the only series with ARM64 wheels. That release carries
    **13 open advisory records** (including a statically-linked OpenSSL one fixed in
    48.0.1). This app signs evidence; installing that quietly would be security
    theatre. If your machine genuinely has Visual Studio Build Tools **and** a Rust
    toolchain, `-AllowSourceBuilds` compiles the three natively — an explicit choice,
    never a default.
  - **32-bit Windows is not supported**, and that is a real limit rather than a gate:
    `cryptography` ships no `win32` wheel. 64-bit Windows is required.

---

## D. The end-to-end loop (UI or API)

> **Sources are preconfigured.** On first launch (or during `install.sh --appvm`)
> the curated catalogs (`configs/sources.yml` ~3,200 public-interest outlets, plus
> the markets, political-spectrum and law/IP catalogs — **~3,395 unique domains in
> all**) are seeded automatically — so you can start ingesting immediately.
> (These counts **drift** as the catalogs grow; the live figure is whatever
> `configs/*.yml` currently holds.) Re-seeding is idempotent. Disable auto-seed with
> `OO_AUTOSEED=0`; re-seed manually with `python scripts/seed_sources.py` or
> `POST /api/sources/seed-defaults`. Feed URLs/robots policies change over time; the
> ethical fetcher refuses anything it can't confirm, so prune/extend the list to suit
> your investigation.

**In the UI:** **go online** once (the airplane-mode toggle → one consent popup) and
**collection runs itself** in the background — stratified across languages and source
tags, robots-respecting and rate-limited. Then **search in Explore** (the sidebar tab; pressing
Enter in the omnibar, top bar or Ctrl/⌘-K, opens Explore in a new browser tab) — the
analysis of the matching articles appears under the results, where you filter, read, run Boolean queries and **export** (CSV/JSON, methods
appendix, signed evidence). You can still add a source and *Ingest* a single feed or URL
manually from **Settings → Advanced → Collection / Sources**.

**Via the API:** every request that changes something (POST, PUT, PATCH, DELETE) must carry the
app's **action token** in the `X-OO-Action-Token` header, or it is refused (403). The app makes a new
token each time it starts, and a program on this computer must read it first; the app's own pages
do this for you. In a shell:
```bash
# read the token once per app start (again after the app restarts)
H="X-OO-Action-Token: $(curl -s http://127.0.0.1:8000/api/legal/action-token | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
```
```powershell
# Windows PowerShell: read the token, then pass -Headers $H on every write
$H = @{ "X-OO-Action-Token" = (Invoke-RestMethod http://127.0.0.1:8000/api/legal/action-token).token }
Invoke-RestMethod -Method Post -Headers $H http://127.0.0.1:8000/api/sources/1/ingest
```
Every write below passes it with `-H "$H"`; reads (GET) need nothing.
```bash
# add a source
curl -X POST -H "$H" http://127.0.0.1:8000/api/sources/ -H 'Content-Type: application/json' \
  -d '{"name":"Example News","domain":"example.com","rss_url":"https://example.com/feed.xml"}'

# ingest its feed (ethical: robots.txt respected fail-closed, rate-limited)
curl -X POST -H "$H" http://127.0.0.1:8000/api/sources/1/ingest

# or ingest a single article URL under that source
curl -X POST -H "$H" http://127.0.0.1:8000/api/ingest -H 'Content-Type: application/json' \
  -d '{"source_id":1,"url":"https://example.com/some-article"}'

# Boolean full-text search (AND / OR / NOT, "phrases", parentheses)
curl 'http://127.0.0.1:8000/api/articles?query=(climate OR energy) AND policy NOT opinion'

# export the filtered set
curl 'http://127.0.0.1:8000/api/articles/export?format=csv&query=climate'
```

The machine-readable API schema is at **http://127.0.0.1:8000/openapi.json**. The interactive Swagger page is off by default (it loads assets from third-party hosts); a developer can start the app with `OO_API_DOCS=1` to get it at `/docs`.

---

## E. Analysis capabilities

All are local-first and degrade loudly (never fabricate). Full schemas at `/openapi.json`.

**Local LLM (Ollama).** Set it up from **Settings → AI**: an in-app,
**checksum-verified** Ollama installer (Linux) plus a **model download queue** (real
byte progress, cancel), an active-model picker and an editable-prompts panel. Or install
Ollama yourself from **ollama.com** and `ollama pull llama3.2:3b`. Model pulls egress
over **clearnet via the Ollama process** (not the app's Tor path) — disclosed at
consent. The top-bar LLM pill shows live status (click it to open Settings → AI); each
search result has **Summarize** and **Translate** buttons. API:
```bash
curl http://127.0.0.1:8000/api/llm/health          # {available, installed_models}
curl -X POST -H "$H" http://127.0.0.1:8000/api/llm/articles/1/summarize -H 'Content-Type: application/json' -d '{}'  # persisted with provenance
```
If Ollama isn't running, these return HTTP 503 with a clear message — not a fake summary.

**Commodity prices + honest correlation.**
```bash
curl -X POST -H "$H" http://127.0.0.1:8000/api/commodities/Nd/prices -H 'Content-Type: application/json' \
  -d '{"points":[{"observed_on":"2026-01-01","price":100,"unit":"kg"}]}'
curl 'http://127.0.0.1:8000/api/commodities/Nd/correlation?query=neodymium'
```
Correlation returns a real coefficient + p-value + n from scipy (Pearson/Spearman),
with a "correlation ≠ causation" caveat; too little overlap → `insufficient_data`.

**Monitoring.** `POST /api/monitoring/health` performs real reachability
checks (through the ethical fetcher); `GET /api/monitoring/anomalies` flags
article-volume spikes by z-score. **Email:** `POST /api/sources/{id}/ingest-email`
(IMAP) folds messages into the same searchable corpus.

**Image metadata verification.** `POST /api/verify/image-metadata`
(upload an image) returns its format, dimensions, EXIF and GPS with plain factual
observations (e.g. editing-software tag present, no capture timestamp). Scoped
honestly as *metadata checks* — **not** deepfake/manipulation detection (that was
fabricated and was quarantined off the working tree; see
[docs/QUARANTINE_ARCHIVE.md](QUARANTINE_ARCHIVE.md)).

**Signed evidence bundles.** The analysis window's **Export signed
evidence** button (or `POST /api/reports/evidence`) produces a Merkle-rooted,
Ed25519-signed bundle. Anyone can verify it offline, without this app:
```bash
python scripts/verify_evidence.py evidence-bundle.json   # exit 0 = verified
```

**Chain of custody.** The **Chain of custody** UI panel tracks signed,
tamper-evident provenance and lets you toggle its behaviour at runtime:
post-quantum signatures, anchoring mode (offline `local` vs Bitcoin-anchored
**OpenTimestamps**), and auto-logging on ingest. Toggles are *preferences* — the
panel shows the **effective** state, so nothing claims to be on when its extra
isn't installed. API:
```bash
curl http://127.0.0.1:8000/api/custody/settings                       # effective state
curl -X PUT -H "$H" http://127.0.0.1:8000/api/custody/settings \
  -H 'Content-Type: application/json' -d '{"pqc_enabled": true}'
curl -X POST -H "$H" http://127.0.0.1:8000/api/custody/log -H 'Content-Type: application/json' \
  -d '{"item_id":"article:1","item_hash":"<sha256>","action":"ingest"}'
curl -X POST -H "$H" 'http://127.0.0.1:8000/api/custody/export' > custody-bundle.json  # offline-verifiable
python scripts/verify_custody.py custody-bundle.json                   # exit 0 = verified (3 = older, weaker format)
```
If the signing key changed and the previous key could not vouch for it (keys re-created after a
restore or a lost key folder, a post-quantum key re-created, or post-quantum signing turned off before
0.5.1), the check refuses until you add `--accept-unendorsed-rotation`. It then exits 4 and says the
change was unendorsed: accepting it proves nothing about who made that change, so use it only if you
know from elsewhere why the key changed and which key follows.
Full model, threat model, and privacy caveats: [USER_MANUAL.md](USER_MANUAL.md).

---

## What "ethical ingest" guarantees

- robots.txt is fetched, cached per host, and **fail-closed**: if it can't be
  confirmed (network error, timeout, 5xx, or a restricted 401/403), the URL is
  **not** fetched.
- A per-host minimum interval is enforced (honouring `Crawl-delay`).
- One fetch path, an identifying User-Agent (in protected mode a generic one, except in API and dump requests to Wikimedia's servers), HTML only for articles — no raw bypass.
- Extraction uses trafilatura; if no real article body is found, nothing is stored
  (no fabricated "No Title / No Content" rows).
- Every stored article carries provenance: source, original URL, canonical URL,
  content hash (used for dedup), fetch time.
