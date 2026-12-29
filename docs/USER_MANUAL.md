# Open Omniscience — User Manual

*An open-source, ethical, local-first intelligence platform for investigative
journalism.* This manual is the friendly, end-to-end guide: what the app is, how
to install and run it, and a tour of **every tab, control, setting and workflow**,
followed by a technical reference (data locations, environment variables, the full
HTTP API) and troubleshooting.

> **In one sentence:** Open Omniscience ethically gathers news (and Wikipedia
> edits, and market prices) into one searchable, deduplicated, provenance-tracked
> SQLite database on *your* machine, lets you analyse it (search, trends, maps,
> framing, local-LLM summaries), and can produce **cryptographically signed,
> offline-verifiable evidence** of what it held and when.

**Design promises that shape everything below:**

- **Local-first & private.** Everything runs on `127.0.0.1` (loopback only). No
  accounts, no telemetry, and your library is never uploaded. Nothing connects until you
  agree to go online (or, to install a local AI model, agree in the window provided for
  that). The app then fetches the sources you have enabled and, by default, public data
  services (Wikidata, Wikipedia, statistics, markets, calendars, hazard alerts, legal
  texts). A few functions that you start or switch on also send something, such as a
  topic you type (DuckDuckGo) or the DOIs of the medical papers you keep (Crossref). The
  network consent window lists every kind of site, and `docs/SECURITY.md` gives the
  complete list.
- **Honest numbers only.** Every figure is a real `COUNT(*)`, a real on-disk byte
  size, or a real statistical aggregate with its sample size and caveat. The app
  would rather show an error than invent a value. (Several earlier "AI detection"
  features that faked scores were removed — see `docs/HISTORY.md`.)
- **Ethical ingestion.** One fetch path. `robots.txt` is respected **fail-closed**
  (if in doubt, it does *not* fetch), every host is rate-limited, and nothing is
  stored unless a real article body was extracted.

---

## Table of contents

1. [Install & first run](#1-install--first-run)
2. [The 60-second tour](#2-the-60-second-tour)
3. [The tools, one by one](#3-the-tools-one-by-one)
   - [Home](#30-home) · [Activity & Task manager](#30a-activity--the-task-manager) ·
     [Feed](#30b-feed) ·
     [Explore: search](#31-search) · [Explore: the analysis](#31a-analysis--the-corpora-window) · [Collect](#32-collect-in-settings--advanced--collection) ·
     [Sources](#33-sources-in-settings--advanced--sources) · [Library](#34-library) · [Markets](#35-markets) ·
     [Indices](#35a-indices) · [Insights](#36-insights) ·
     [World map](#36a-world-map) · [Agenda](#36b-agenda) ·
     [Living sources](#36b-living-sources) · [Climate](#36c-climate) · [Observatory](#36d-observatory) · [Medical papers](#36e-medical-papers) ·
     [Wikipedia](#37-wikipedia-in-settings--wikipedia) ·
     [Evidence & custody](#38-evidence--custody) · [Settings](#39-settings) ·
     [Help & docs](#310-help--docs)
4. [Common workflows (how-to)](#4-common-workflows-how-to)
5. [Technical reference](#5-technical-reference)
   - [Where your data lives](#51-where-your-data-lives) ·
     [Environment variables](#52-environment-variables) ·
     [Optional extras](#53-optional-extras) ·
     [The HTTP API](#54-the-http-api) ·
     [Memory on a small machine](#55a-memory-on-a-small-machine--the-one-real-ceiling)
6. [Troubleshooting](#6-troubleshooting)
7. [Glossary](#7-glossary)

---

## 1. Install & first run

Open Omniscience targets **Python 3.13** on Debian-based Linux (it is designed for
a **Qubes OS** Debian AppVM, but runs on any modern Linux). It is a single-user,
local-first app.

### Easiest: the one-line installer

```bash
curl -fsSL https://raw.githubusercontent.com/ideotion/Open-Omniscience/HEAD/scripts/bootstrap.sh | bash
```

This clones the repo and runs `./install.sh`, which is **seamless — it asks nothing**.
It installs the default set — **Core** (scrape, store, search, export) plus the
**Analysis** extra (statistics, keyword/entity analytics, market correlation via
scipy/scikit-learn; optional spaCy for real named-entity recognition) plus compression —
then creates an **Open Omniscience** launcher in your apps menu and on the Desktop and
**auto-launches** the app in your browser at `http://127.0.0.1:8000`. (Set
`OO_COMPONENTS` to override the component set.) On-device summarise/translate needs a
local model — install **Ollama** from **Settings → AI** (in-app verified installer) or
from ollama.com. Re-run `install.sh` any time.

> Always inspect a script before piping it to a shell. The
> [`bootstrap.sh`](../scripts/bootstrap.sh) is tiny; you can also clone the repo
> and run `./install.sh` yourself.

**On Qubes:** run `sudo ./install.sh --template` inside the TemplateVM, reboot the
AppVM, then run `./install.sh` in the AppVM.

### Developer / manual install

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -e ".[analysis,dev]"     # core + analysis + test tooling
pytest -q                            # full suite should be green
open-omniscience                     # serves http://127.0.0.1:8000
```

On first launch the app **auto-seeds a worldwide catalog (about 6,600 sources over about
6,400 domains, across news, markets, the political-spectrum set and official law/IP portals)** so you
have something to ingest immediately, initialises the SQLite database and FTS
index, and (if enabled) starts the background scheduler.

### The first-launch page (language → terms → passphrase)

On a **fresh install** the very first thing you see is the self-contained, offline
setup page at `/unlock`, in three steps **before the app opens**:

1. **Choose your language** — pick from the 12 interface languages; the whole page
   switches live and your choice carries into the app.
2. **Read and accept the legal documents** (shown in your language; French is
   authoritative). **Accept and continue** to proceed, or **Decline** — declining
   **uninstalls the app** (a typed-confirmation sub-panel makes sure an accidental
   click never wipes anything).
3. **Create your corpus passphrase.** New databases are **SQLCipher-encrypted on disk
   by default**, so you pick **THE passphrase** here (entered twice to confirm). It is
   one stable secret, like a user ID, with **no recovery and no decryption
   alternative** — a lost passphrase costs re-collection time, because the corpus is
   rebuilt from the web. Full rationale and the honest threat model are under
   [Settings → Advanced → Safety](#39-settings).

On **later launches** the store is already created, so you go straight to a single
**unlock** prompt for the same passphrase. Headless/scripted runs supply it with
`OO_DB_PASSPHRASE`; plaintext operation stays an explicit choice (`OO_DB_PLAINTEXT=1`).

**While the library opens.** A large library can take a while to open after the unlock. The
app answers at once with a **Preparing your corpus…** page that names the step it is on
(opening the database, refreshing search statistics, loading the source catalog, counting
your corpus) and opens the app by itself when the library is ready; a link you followed
with a search in it is kept. If the database cannot be opened, the page says so and asks
you to restart the app; the diagnostics log names the step that failed.

### The guided setup & the Home screen

Once you're in, a one-time in-app **guided setup** (a stepped dialog) can walk you
through your first choices: it opens on a **Language** step and ends on a **Finish**
step that states the app **boots offline** and offers a *"Go online & start
collecting"* button. That step shows the same list of what the app will contact as the
network-consent popup (below), and pressing the button is your consent; the guide never connects on its own. You can re-run it any time
from **Settings → General → "Re-run the first-launch guide."**

After that, the app opens on **Home**, which leads with your **Briefing** — a feed of
honest **Leads** (see [3.0 Home](#30-home)) — above a compact **at-a-glance** strip of
live counts. You don't need to seed anything by hand: the curated catalog **auto-seeds
on boot**, and going online **starts collecting automatically**, after which **Search**
has real articles in it.

**The shell.** Navigation lives in a **left sidebar** — a **flat list** of the data
tools: **Home · Feed · Explore · Insights · Observatory · World map · Governments ·
Agenda · Climate · Indices · Commodities *(advanced)* · Living sources · Library** (at the
**Essentials** interface depth only Home and Feed are pinned and the rest sit behind a
labelled **Show more** row; see [3.](#3-the-tools-one-by-one)) (it collapses to an icon rail on narrow windows but never
disappears). A **Settings** button sits at the **bottom of the sidebar** (with the
collapse toggle), and a **minimal top bar** above the content carries:

- **The search / command bar (⌘K / Ctrl-K).** Type to jump to any tool, run a common
  action, open any document — or federated-search your data (see [3.1 Search](#31-search)).
  The full search, with its analysis, is the **Explore** tab.
- **Live status** — a backend health dot and an **LLM** pill (click it to open
  Settings → AI).
- **Task manager** — a button that opens the [task-manager window](#30a-activity--the-task-manager).
- **Airplane mode** — the one network on/off switch (a plane glyph whose *fill* is the
  state; filled = offline). On first launch, while offline, a small coachmark points at
  it and invites you to go online when ready.
- **Language switcher** — all 12 languages in one menu (the flag is only a cue; the
  native name is the identifier). One click re-translates the whole UI.
- **Help (?)** — opens the in-app documentation reader (this manual and the other
  guides), searchable and fully offline. (The interactive Swagger/ReDoc pages are off by default, see §5.4.)
- **Shut down (power)** — stops the server cleanly; your data is untouched, and the UI
  is replaced by a "you can close this tab" overlay. (This is *not* uninstall or a
  wipe.)

**Settings** opens from the **Settings button at the bottom of the sidebar** (the
command palette also jumps straight there); see [3.9 Settings](#39-settings).
**Appearance** (**Settings → Graphics**) offers **14 colour themes + System**, accent,
density, a bundled-typeface picker, and sidebar collapse. Everything is
stored locally; nothing is transmitted.

### Recent additions (0.0.8 live-test cycle, June 2026)

> **Historical snapshot.** This section describes the app as of the 0.0.8 cycle
> (June 2026); the app has moved on since. `CLAUDE.md` is the live source of truth
> for what shipped after — see `docs/ledger/shipped.csv` for the index.

- **The network switch is an airplane-mode toggle (top bar):** one constant
  airplane glyph whose **fill is the state** — filled means offline engaged
  (every new network request refused instantly; one in-flight request may
  finish). **Every transition back to online asks first**: a single consent
  popup says which action needs the network and lists your machine's **local
  interface addresses** (read from the kernel's own tables — never a network
  call; the app deliberately does not fetch a "what is my IP" echo, because
  that would itself be traffic). Beyond those local addresses, the internet
  sees whatever public address your ISP or VPN presents. Starting a collection
  pass, importing market feeds, adding a watched Wikipedia page or downloading
  a dump all pass through the same consent when offline, and the toggle
  repaints immediately on every transition — it never waits for the next poll.

  **Airplane mode is a socket-level guarantee, not just a per-call convention.** As
  informed consent about the app's *own* protection: while airplane mode is engaged the
  app installs a **process-wide guard** over the low-level socket calls
  (`getaddrinfo` / `create_connection` / `connect`), so **any** attempt to reach a
  non-loopback address — from any code path, a third-party library, or a DNS prefetch —
  raises before the real socket is used. Loopback (127/8, ::1, `localhost`) and Unix
  sockets always pass through, so the app's own server, a local Ollama and the file
  database keep working. It is transparent while you're online (zero cost during
  collection). Set `OO_AIRPLANE_SOCKET_GUARD=0` to disable it (for an exotic deployment
  that proxies loopback elsewhere).
- **Layered mind-map & word cloud (Insights):** a true radial mind-map (centre →
  arms → outward leaves) across three zoom layers (keywords ↔ families ↔
  super-groups), with a word-cloud second view, a date-spectrum control, a
  text-size slider and ⛶ Enlarge. Font size always encodes shared-article volume.
- **Pre-created super-groups:** a bundled starter set (drafted from real field
  logs) seeds at startup; your own edits and deletions always win.
- **World map is now a choropleth (ooMap):** the tab shades countries by a measured
  dimension (sources · articles · keyword mentions · tone), with in-map controls for the
  measure, country↔continent granularity, a Places overlay, a Signals layer with a
  moment-in-focus slider, a Server-IPs layer, wheel zoom, drag-pan and ⛶ Enlarge. See
  [3.6a](#36a-world-map).
- **Event dates, places, people and organizations extracted from text:** the
  date extractor reads six languages, numeric formats and anchored expressions
  ("yesterday", bare weekdays, "June 11"); the location extractor finds
  gazetteer cities and country names; the entity extractor surfaces **people**
  and **organizations** as two deliberately separate classes (an honorific-led
  name and a repeated acronym answer different questions — each entry records
  which rule found it). All feed the article reader's metadata header, which
  separates **"From the source"** from **"Deduced by this app — less reliable"**
  (dashed box): extractions are lexical candidates with snippet provenance,
  never confirmed facts.
- **Per-language keyword exports:** the diagnostics keyword log caps at 5,000
  keywords *per dominant language*, so minority-language vocabularies are never
  crowded out of analysis by English volume.
- **Wikipedia offline dumps:** the editions list loads correctly again and is
  multi-selectable — download several language editions in one queued run.
- **17 themes and bundled open-source fonts:** nine new colorways (Arctic,
  Solar, Forest, Aubergine, Garnet, Cyber, Mist, Dawn, Mint) join the original
  set, and six SIL-OFL typefaces now ship **inside the app** (Cantarell, Inter,
  Outfit, Manrope, JetBrains Mono, Source Serif 4 — see
  `src/static/fonts/README.md`): nothing to download, no font request ever
  leaves your machine. Some themes pair with a font (Arctic→Inter,
  Cyber→Outfit, Sepia/Paper→Source Serif); the new **Typeface** picker in
  Settings → Graphics overrides any of them, and the article reader uses the
  bundled serif. Form widgets (sliders, checkboxes, native dropdowns) now
  follow the theme too.

**A note on “FOOS”.** Browser tabs the app opens (Lead investigations, the
local article reader) are suffixed **“· FOOS” — Free Open OmniScience**: short
enough for narrow tab strips while keeping the app identifiable. It is the
alpha working name; a proper rename may come later.

**One icon, one interface.** The installer creates **one launcher** — **Open
Omniscience** → `http://127.0.0.1:8000/` — a discoverable, customizable sidebar
app that adapts smoothly to your window size (the sidebar retracts to an icon
rail on narrower windows). An experimental second interface ("Desk") existed
during earlier cycles and was retired in 0.0.8; its history is in
[`DESIGN.md`](DESIGN.md).

**Running in the background, with the browser closed.** The app lives in its launcher
window, not in the browser tab. You can close the browser at any time: collection,
Wikipedia and map downloads, backups to a folder or drive, imports, the AI jobs (model
downloads, language detection, the AI checks) and the diagnostics archive all keep
running. This is the way to leave a machine collecting for days while saving the memory a
browser takes (often 0.5 to 1 GB, which matters on a small VM).

While the app runs, the launcher window shows a **panel**, and it stays there for as long as
the app runs: there is one window, on Linux, macOS and Windows alike. At the top it shows
whether the app is locked, the network and collection state, the server's memory and CPU,
and what is running now. Below that is an **activity log**: one timed line for each thing
that happens (collection starts or stops, a download reaches 40 %, a backup finishes, the
network goes offline, the app stops answering and answers again), added one after the other
for as long as the app runs, newest at the bottom. Scroll back with the arrow keys, PgUp and
PgDn or the mouse wheel; End goes back to the newest line. Click the buttons, or press the
key shown on each:

- **Open UI (o)** opens the app in your browser again.
- **Pause collection (p)** stops collecting and puts the app in airplane mode. To resume,
  open the UI: going online always passes through its consent window, never the terminal.
- **Server messages (l)** shows the server's own messages, which are kept off the panel meanwhile
  (not on Windows, nor after an update made from Settings); press any key to come back.
- **Stop app (s)** stops the app, once you type **y** to confirm. It names the jobs that would end.
- **Collection speed (m)** switches between the maximum and the 500 kbit/s target, as the speed button in the app's top bar does.
- **Tab** (Shift-Tab goes back, a click on its line works too) chooses a job in the Processes list (collection keeps its own button, **p**). The buttons the task manager
  offers for that job then appear: **Pause (a)**, **Resume (r)**, **Cancel** or **Stop (x)**, which you confirm by typing **y**, and
  **+** and **-** to move a waiting download earlier or later. Esc lets go of the job. A download is resumed from here only while
  the app is online and its connection settings are the ones you approved the download with; otherwise nothing is sent, and
  your browser opens and asks there.

Between the status at the top and the activity log, **Processes** lists the jobs as the browser's task
manager does: collection, imports, downloads, backups and the AI jobs, each with its progress, its
counts, a download's measured speed, and the reason when it is paused or has failed. When the app is too
busy to answer, the last list stays, with the time it was read.

The panel is there however the app was started, also right after an install or an update with the `curl`
command. On Linux and macOS, after an update made from Settings, keep the window open: it waits while the
app is updated and then shows the new version, and closing it stops the app, as before. (On Windows that
update opens a new window.) If the app was started without a window, opening it again from its icon shows a
panel that only watches: closing that one leaves the app running, and it says so.

The panel does not close on its own while the app runs, even when the app is busy or the
computer was asleep and the app takes a while to answer: it says how long the app has been
quiet and keeps trying. It ends when the app ends.
The panel never asks for your passphrase: if the app is locked, it says so, and you unlock
it in the browser. Closing the launcher window or pressing Ctrl-C still stops the app, as
before. Set `OO_PANEL=0` to start without the panel. The AI tools that answer in the page
(bulk summarize or translate, AI keyword extraction, prompt runs) keep going too once the
tab is closed, and show in the panel. To stop one, open the UI and press **Stop**
on its row in the task manager, or **Cancel** in the page (the panel's own Stop app stops
the whole app): it stops after the article in flight, and the articles already done stay
stored. The keyword index of articles Insights has not indexed yet also catches up on
its own while the app is idle. Only two things need the tab to stay open: an upload you are
sending from the browser, and a file the browser is downloading. The panel needs Python's curses module, which Windows gets from the windows-curses package: the installer
adds it on Intel and AMD PCs, and on an install made before this version you can add it with
`.venv\Scripts\python -m pip install windows-curses` in the app's folder. Windows on ARM has
no build of it yet, so there the app starts without the panel.

---

## 2. The 60-second tour

The core loop is:

> **Pick/add a source → Collect → Explore (search and analyse) → Export / sign.**

1. **Settings → Advanced → Sources** — a worldwide catalog is already seeded; add your own if you like.
2. **Settings → Advanced → Collection** — fetch a source's RSS feed or paste a single article URL.
   Or let the **scheduler** do it by itself, pass after pass, while you are online. Collecting needs the
   network: the airplane button in the top bar must be off, and turning it off asks you
   first.
3. **Home** and **Feed** — read what came in: Home as measured signals (Leads), Feed as
   a plain stream of articles.
4. **Explore** — Boolean full-text search across everything you've gathered; the
   analysis of the matching articles appears under the results.
5. **Insights / Observatory / World map / Governments / Agenda / Climate / Indices /
   Commodities / Living sources** — optional views on top of the corpus and of public
   data (patterns, space-time, law, dates, climate records, prices, what changed).
6. **Export** — CSV/JSON, or a **signed evidence bundle** anyone can verify
   offline.

Pick any tool from the sidebar, or just press **⌘K / Ctrl-K** and type where you
want to go. For a short walk through the sidebar's tabs at your interface depth,
choose **Take the tour** (Settings → General, Help & docs, or the command palette).
It starts only when you ask, changes nothing and keeps no record of having run. The active view refreshes itself live (every few seconds) while it's on
screen, and actions confirm with small toast notifications in the corner.
Destructive actions always ask first.

---

## 3. The tools, one by one

The sidebar is a **flat list** of the data tools (top to bottom):

- **Home · Feed · Explore · Insights · Observatory · World map · Governments · Agenda ·
  Climate · Indices · Commodities *(advanced)* · Living sources · Library** — plus the
  **Settings**
  button at the bottom of the sidebar. Help opens from the **?** button in the top bar.
  There is no "Collect" tab: collection lives in Settings.
- **Explore** is one page: the search box on top, and the analysis of the matching
  articles under the results as soon as a search returns (see [3.1](#31-search) and
  [3.1a](#31a-analysis--the-corpora-window)). A keyword
  clicked inside the app opens its analysis on this page; a keyword in the article
  reader, a Home Lead's **Open corpus ↗** and Enter in the omnibar open it on Explore in
  a **new browser tab**.
- **Interface depth** (Settings → General) changes what the sidebar *pins*, never what
  you can reach. At **Essentials** only Home and Feed are pinned and the other tabs sit
  behind a labelled **Show more** row; **Standard** and **Full** list every tab. The
  command palette (Ctrl/⌘-K) reaches every tab at every depth.

**Content-first.** The sidebar shows the *data*; the acquisition and maintenance
surfaces live in **Settings**: **Collect** (the scheduler + manual ingest), **Sources**
(the catalog), **Wikipedia** (change-tracking + offline dumps), **Evidence & custody**
and the **source-integrity desk** are all reached from Settings (documented in their own
subsections below). Settings opens from the **button at the bottom of the sidebar**; the
command palette also jumps straight there.

A few names changed to be plainer (the controls are the same): **Ingest → Collect**,
**Database → Library**, **World law → Governments** (now with **Countries · Map · Law**
subtabs), **Markets → Commodities** (with **Indices** split out). Jump to any tool with
the command palette (Ctrl/⌘-K).

### 3.0 Home

**What it's for:** your **briefing** — a triage feed plus orientation.

- **Briefing (the feed):** the app gathers and measures in the background, then
  surfaces candidate stories as **Leads** (the on-screen name for the briefing cards)
  grouped into editorial buckets (*rising, overtold, undertold, investigate,
  check-the-framing, watch, context, data integrity*). Each Lead is **one measured
  signal + evidence links + a caveat** — never a verdict, and there is **no "trust
  score"** (forbidden in code).
- **Flip cards — the warning lives on the back.** A Lead is a **two-sided flip card**:
  the **front** is the lead at a glance; **click it (or press Enter)** and it flips to a
  **back** that carries the **caveat, the method, why it fired, the evidence, and an
  "Open corpus ↗"** button (which opens that Lead's exact article set in a new analysis
  window). The caveat is in the DOM by default, right beside the action — it is never
  hidden behind a calm toggle. **+ Add to draft** pins a Lead; **Dismiss** hides it
  (reversible). The feed is cached (instant) and **self-updates** — it recomputes in the
  background after each scrape pass and re-polls on its own; there is no Refresh button.
- **Newsletter draft:** pinned Leads + your notes, exported as **Markdown** in which
  every claim already carries its source links, method and caveat — reproducible
  journalism. For a signed copy of the underlying articles, use Evidence & custody.
- **Content-first layout:** a compact **at-a-glance** strip is pinned at the top (live
  counts + whether automatic collection is running), and the Leads below can be filtered
  by **family** via vertical subtabs (an **"All Leads"** default lens, plus one tab per
  bucket with its own hue). The curated catalog auto-seeds and collection starts when you
  go online, so an empty Home simply shows an honest empty state — no welcome card. *(The
  old hero greeting and the "Quick actions" row were removed — Home opens straight on the
  Briefing.)*

**When a hazard feed fails.** The header of the **Alerts** panel shows when the hazard
snapshot was taken and how old it is. If the earthquake feed (USGS) or the disaster feed
(GDACS) failed at the last refresh, its earlier records stay, and the header says which
feed failed and the date of the records shown, or that none of its records are shown.
With no snapshot at all it reads *No local hazard snapshot — silence is not safety.*

**A file the app could not read.** If the file holding your annotations, your applied
collapses, your dismissed cards or your dismissal reasons cannot be read, the app does not
treat it as empty. It renames it to `<name>.unreadable-<date and time>` in your data
folder, starts a fresh file, and a line on Home names the copy. Nothing in it is deleted.
The copy is not part of a backup; move or delete it once you have looked at it, and the
line goes away.

### 3.0a Activity & the Task manager

**What it's for:** seeing — and steering — everything the app is doing in the
background, from any tab.

- An **activity chip** in the top bar lights up while work runs (a collect pass, a
  Wikipedia dump, a market import); a persistent **task-manager** button sits beside it
  (it stays reachable even when the app is idle).
- Open the **Task manager** — a proper window (not a popover) with five subtabs:
  - **Active** — every running job: the collect pass, each downloading Wikipedia dump,
    the in-flight fetch (shown as a DOMAIN only), the idle loop, and any paused/failed
    download. Each job shows its real progress and the controls that apply — **Stop** a
    collect pass (this also engages the network kill switch, so you go offline; the
    button says so) and **Pause/Cancel** a dump. No fabricated ETA or rate — only the
    real byte progress the owner reports.
  - **Queue** — jobs waiting their turn: the single-download Wikipedia-dump queue in
    order, with **↑ / ↓** controls to reorder it (pull a small French dump ahead of a
    huge English one).
  - **Schedule** — the real scheduler facts: state (running / idle / stopped),
    current-pass progress (domain only), cadence, last run, and the backend's own
    next-run time shown as honest relative time (the method is in the hover bubble —
    never a fabricated countdown).
  - **Coverage** — per-tag scraping reach and freshness (how much of each topic/tag your
    collection is actually touching, and how fresh it is), so you can see gaps.
  - **System** — live process vitals (CPU, RAM, download rate). *(Vitals moved here out
    of the top bar.)*
- The window reads **live from the systems that own the work**, so it can never
  disagree with what is actually happening — no shadow state.
- **Live statistics** is a line above the tabs that opens with a click. For collection,
  analysis, downloads, the local AI, a backup import and this computer it shows the **last 60
  seconds**, the **average**, the **highest** value and, for what is counted, the total since
  the app started. The average leaves out the time in which nothing was counted. For the
  processor and the memory it is the average of all readings. A figure the app cannot measure
  says **not measured** and why. **Totals by day**, folded below, keeps the last 90 days:
  numbers only, no titles, words, addresses or source names. That file is **not encrypted**, is
  in no backup or export, and is erased with the app's data. Nothing of this leaves your
  computer.

### 3.0b Feed

**What it's for:** reading your corpus as a **stream** rather than as a set of measured
signals. Home tells you what stood out; the Feed just hands you articles, one after the
other, and lets you scroll.

- **Two orders, both stated.** **Newest first** is publication date, newest at the top.
  **Shuffled** is a fixed order chosen by a **seed**: the position of an article depends
  on its id and that seed and **nothing else**. Every page carries its own method line
  saying which of the two you are reading.
- **The shuffle is a browse aid, not a recommender.** There is **no engagement scoring
  of any kind** — nothing measures what you opened, how long you stayed, or what you
  skipped, and **no reading history is kept or consulted**. Two people with the same
  seed and the same corpus see the same order. That sentence is part of the method text
  the page prints, so it cannot quietly stop being true.
- **What is left out, counted.** The Feed shows articles that are **not quarantined**
  and whose **source has been qualified**. Both exclusions are **counted exactly** and
  shown on the first page, so a short feed on a full corpus reads as *"your sources have
  not been qualified yet"* — which is actionable — rather than as *"you have nothing"*,
  which would be false. Those two counts describe the corpus rather than the page, so
  they are computed once and do not change as you scroll.
- **Where you stopped.** Scrolling keeps its place across sessions by storing **one
  position marker** in your browser — a seed and a single cursor, never a list of what
  you read. **Settings → General → Feed scrolling history** has the two controls:
  **Reshuffle** (a new seed, a new order, back to the start) and **Start from the top**
  (same order, position cleared).
- **The honest gap in each order.** Collection keeps running while you scroll, and each
  order misses newly-arrived articles differently: in **Shuffled** they can fall *below*
  the point you have reached (reshuffling reaches them), and in **Newest first** they
  arrive *above* it (returning to the top reaches them). The page says which applies.
- **Each card** shows the title, source, date, and the article's **own top three
  keywords** — the keywords of that article, not of whatever you searched. **Read more**
  expands the summary **in place**; the title opens the article in the local reader.

### 3.0c Simple view

**What it's for:** reading what your corpus holds without learning thirteen tabs first. The
simple view is a second, task-first interface over the same app, the same data and the same
safety rules. It removes screens, not information: every figure keeps its method, count and
caveat one click away.

- **The switch.** The **Simple** switch in the top bar turns it on and off. The choice is
  remembered on this device (in this browser) only. Turning it off brings back the full
  interface exactly as it was; nothing is reset or lost.
- **Six views** replace the sidebar's tabs:
  - **Today**: the leads that stand out in your corpus, the rising topics, and the
    network state with a **Go online** button.
  - **Read**: your articles as a list, newest first or mixed. Choosing a country on
    **World** scopes the list (and its summary) to the articles from that country's sources.
  - **Search**: the same search as the full view. Type a word, a name or a phrase; quotes
    give an exact phrase and OR either word. **Open the full analysis** takes the same
    search to Explore.
  - **World**: the countries your articles come from, ranked by how much they cover. A
    country here is the one each source is catalogued under, never where a story happened.
    A click on a country scopes **Read** and its summary.
  - **Numbers**: the market series and climate records already stored on your computer,
    each with its newest value and its date. This view only reads: prices and climate
    records are fetched, with your consent, in the full view.
  - **More tools**: a link to every tab of the full view, and the **Add a source** form.
    A tool opened from here shows a **Back to simple view** bar that returns you to where
    you were, with your search still in place.
- **The ⓘ button.** Every card and figure carries one. It opens the caveat, the method,
  the count (n), the source and the date. It works with the keyboard, touch and screen
  readers.
- **The marks.** A figure that needs a second look shows a small mark beside it, so you
  know the ⓘ holds something worth opening: **~** approximate, **◐** partial, **◷** may be
  out of date.
- **What never changes.** The simple view hides none of the app's safety surfaces. The
  network consent prompt, airplane mode and the Tor state in the top bar, the lock screen,
  the confirmation before anything is deleted, notices and error messages all stay
  visible and work exactly as in the full view.

### 3.1 Search

**What it's for:** finding articles in your corpus. Search is the top half of the
**Explore** tab in the sidebar; the analysis of the articles it matched
([3.1a](#31a-analysis--the-corpora-window)) appears right under the results, with no
button to press. A search with no words and no filter simply lists every article and
analyses nothing.

- **Boolean query** — supports `AND` / `OR` / `NOT` (or `-word`), `"exact phrases"`, and
  parentheses with correct precedence, e.g.
  `(climate OR energy) AND policy NOT opinion`. Backed by SQLite FTS5 and fully
  parameterised (no injection).
- **Arabic, Chinese and Japanese words are found however they are written.** An Arabic
  word matches with or without vowel marks and whatever its spelling of alef, teh
  marbuta or alef maksura (أحمد finds احمد, مدرسة finds مدرسه), and a Chinese or Japanese
  word is found inside a longer run of text (东京 finds an article that says 东京大学).
  Chinese is split into words by jieba on every install; Japanese by sudachipy, which
  comes with the optional `[segmentation]` extra. Articles indexed before this version
  keep being found the way they always were, and are found by word too once **Re-index
  search** (Settings → Advanced → Diagnostics) has run.
- **Filters:** Source (exact name), Language (code like `en`), and a **time-range**
  control — From/To date fields, a draggable range bar, and quick presets
  (1M · 6M · 1Y · 5Y · All) — the *same* control used on Markets, Insights and the
  Analysis window. Left at its full span it excludes nothing; narrow it to scope the
  search to a period. All optional.
- **Search** runs the query; the results table shows **Title · Source · Published ·
  Language**, and a count (`N result(s)`, and how many are shown if truncated).
- **Per-row actions:** **open** (a clean offline copy of the stored article),
  **source ↗** (the original URL), **Summarize** and **Translate** (local LLM, if
  Ollama is available).
- **Exports:** **Export CSV**, **Export JSON**, and **Export signed evidence** — a
  tamper-evident, signed bundle of exactly the articles matching your query (see
  [Evidence & custody](#38-evidence--custody)). It opens a review first: how many
  articles and sources, what the file holds, that it is plaintext, and which key signs;
  saving is one more click, and the message afterwards lists the file's members and the
  key to give the recipient. Also a **Methods appendix** (a reproducible record of the
  query + method).
- **Local-model runs over the whole match:** **Summarize all** / **Translate all** queue
  a background run of your local model across every matched article (stored with model +
  date, and — being AI output — never fed into the trusted keyword index); **Run
  extractor** runs one of your custom AI extractors over the set; **Synthesize results**
  opens a window where you pick up to 20 members and get one cited local-model pass over
  them (see the deep-dive). Runs are queued and cancellable; the same controls sit in the
  analysis window.

> **Two ways in.** Open **Explore** from the sidebar, or type in the omnibar and choose
> *"Run the full Boolean search"*: both land on the same page with the query prefilled.

**The omnibar (Ctrl/⌘-K), from anywhere:** the command palette is also a
federated search over your data. From two typed characters it shows the first
three hits per group — **articles** (full Boolean FTS), **keywords** (each opens
its corpus window), **sources**, **watched Wikipedia pages**, **Wikipedia texts
held on this machine** (older versions and changed pages' texts the Wikipedia lane keeps,
see 3.7) and **tracked law documents** — with the *true total* behind each group stated in its header.
Everything is index-backed and searched on this machine only; a half-typed
query is never an error. Choosing *"Run the full Boolean search"* lands you in
this tab with the query prefilled, so every capability above stays one step
away.

**What a search refuses, and what it leaves out.** A search made only of exclusions
(`NOT election`, `-election`) names nothing to look for, so it is refused with a plain
message, in the list and in the export alike: add a word to find, or a filter such as
`source:` (`climate NOT opinion` works). When a date range is set, an article with no
publication date cannot fall inside it: the count line then says how many such articles
also matched and were left out (or *at least* how many, or that the number was not counted
across your library's files).

**Search history** is off unless you turn it on, in the analysis's **Advanced** subtab →
**Search history** → *Keep a history of my searches*. It is kept inside your library on this machine (a backup of the library carries it), never in an export of articles and never in a diagnostics file; **Clear the history**
deletes every entry. While it is off, your open search tabs live only in the page's
memory: they close with the page, and tabs an earlier version saved in the browser's
storage are removed. Simple view then keeps only the view, the sort order and the country and language scopes, not your words.

**A link to an outside site asks first.** A click on it, with the left or the middle
button, first asks *Open this external link in your browser?* and shows the full address;
the article and law readers, and a bulletin you open from the app, ask the same way before
any live request.

### 3.1a Analysis — the corpora window

**What it's for:** turning a *set* of articles, or a single keyword, into an analysis
object you can read from every angle. A keyword is a corpus; a single article is a corpus
of one. The analysis lives on the **Explore** page, under the search results. It
appears when you:

- run a search in Explore (or choose *"Run the full Boolean search"* in the omnibar),
- press **Enter** in the omnibar (this opens Explore in a new browser tab),
- click a **keyword** anywhere (Insights, a Lead's back, or the reader, where it opens in a new browser tab),
- click a **Home Lead** (its "Open corpus ↗" opens the *exact* article set, in a new browser tab), or
- click a commodity chart title / **Analyse ↗**.

When an analysis is opened from somewhere else (a keyword, a Lead, a commodity), the
search list is set aside and the page says whose analysis it is showing, so the list and
the analysis never quietly describe two different sets of articles. Several analyses
coexist as **named tabs** in a strip at the top; each is titled by its query and shows the
**article count** it was computed over. The subtabs are:

- **Overview** — a one-glance summary of the set.
- **Keywords** — the ranked keyword table (real co-occurrence / n / PMI, no score).
- **Trend** — the mention/volume trend over time, drawn with the shared interactive chart
  toolkit (wheel-zoom, drag-pan, hover for an exact readout; full-resolution within the
  window, with sparse stretches shown honestly as bars + an early-corpus caveat rather
  than a faked curve).
- **Mindmap** — a deterministic radial keyword map (centre → arms, always outward).
- **Articles** — the member articles (paginated). Columns: **Title · Source ·
  Published · Top keyword**, and every column header is the **sort control** — click one
  to order by it, click it again to reverse; the arrow marks the column in force. Names
  open A–Z, dates and counts open on the largest first. The same choice is in the
  **Sort by / Order** selects above the list, because they are the same two fields: there
  is exactly one sort in this window, so nothing can quietly override your choice. *(The
  sort used to live in **Advanced**, three subtabs from the only list that reads it.)*

  **Top keyword** is this article's OWN most-mentioned keyword with its count, worked out
  when the article was indexed — a different question from the *searched* keyword's count,
  which is the separate `↕ "term" count` button. Where several keywords tie at that count
  the row says **tied**, because the one named is simply the first of them and calling it
  the top keyword would assert a ranking the count never made. An article the re-index has
  not reached yet shows **—**, never a 0: it is missing a measurement, not missing
  keywords.

  Each row opens in the **offline reader**, whose own tab bar is **Read · Summary ·
  Translation · Keywords · Mindmap · Sentiment · Related · Source · Links** — that is
  where you read it, see its **original source** (the link's visible text is the full
  URL), and run **Summary / Translation** on the local model. Those three used to be
  repeated as a per-row arrow and two per-row buttons; they moved to the one page that
  can actually show the result. Bulk **Summarize all / Translate all** are unchanged in
  the action row below. Near-identical copies are badged "N copies = one voice".
- **When/Where/Who** — the dates, places and people/orgs the set mentions, as clickable
  **facets**; clicking a value **drills** into just the articles mentioning it (a refined
  analysis window). Deduced from text, never confirmed.
- **Links** — which member articles **share outbound links**. This surfaces
  *shared-origin structure* on purpose: three articles citing one origin are one source
  wearing three hats, so convergence counts as corroboration only when the paths are
  independent. The goal is the *sources' sources*.
- **Related** — near-identical copies across sources ("N copies = one voice") and shared
  origins, each with a **"Branch into a new corpus →"** that spawns a fresh analysis
  window over exactly those articles.
- **Sentiment** — per-source tone (VADER; the English-only caveat is shown).
- **Sources** — the descriptive provenance of the outlets in the set.
- **Competitive** — how the outlets in the set compare (volume / tone / timing /
  emphasis — descriptive, never a winner or a score).
- **Price** — *(only when the window was seeded from a commodity)* the price curve
  overlaid on your corpus coverage on a shared time axis (co-occurrence, never causation),
  each series on its own real-unit scale.
- **Advanced** — scope the set by **source · language · date range**; a "Filtered" chip
  and summary show what's active. (Sorting moved to the Articles tab, above.)

The action row carries **Methods appendix**, **Export signed evidence**, **Synthesize
results** (the member-selection window), and queued **Summarize all / Translate all / Run
extractor** local-model runs — the same set as the search above it.
When you choose one kind of source under **Show** in the Articles tab, the files this row
exports hold only that kind; the local-model runs still cover the whole set.

### 3.2 Collect *(in Settings → Advanced → Collection)*

> **Where it lives now.** Collection is an acquisition surface, so it moved out of the
> sidebar into **Settings → Advanced → Collection** (content-first). The controls are unchanged.

**What it's for:** getting articles into the corpus — automatically or manually.

**A. Automatic ingestion (the scheduler).** A background worker that collects while you are online, by default one pass after another. Controls:

- **Start / Stop / Scrape now** — run continuously, halt, or run a single pass
  immediately. The status pill shows `running` / `running — scrape in progress` /
  `stopped` and the next run time; the line below shows the last run's tally.
- **Collection speed** slider (a download-rate target). The
  app measures its own real download rate and raises or lowers the number of concurrent
  hosts to track your target, backing off automatically when CPU, memory or the single
  encrypted writer becomes the limit; per-host politeness is never traded for speed.
  *(There is no "max sources per run" cap — over time every source is covered, so none is
  starved.)*
- **Interval (minutes)** — the wait between two passes. Shown only while continuous collection is
  turned off in the saved settings; by default passes follow one another and it does not apply.
- **No mode to choose:** feeds, a bounded crawl, markets, laws and Wikipedia run side by side. **Crawl depth** and
  **Max pages / source** cap the crawl, which never goes past depth 2 or 20 pages per source whatever you enter (the crawler stays inside each source's own domain, honours robots.txt
  fail-closed, is rate-limited, and is hard-bounded — it *discovers* articles, it
  does not mirror sites).
- **Targeting:** **Languages**, **Source types**, and **Tags/keywords (match any)**
  narrow which sources a run touches. **Preview targets** shows how many
  sources match the saved settings (with a breakdown by language and type) *before* you run.
- **Save schedule** keeps these settings. The app always starts in airplane mode, with collection
  stopped: go online to start it.
- **Re-check the laws I watch on every pass** (on by default). While collection runs, the law documents you watch
  are fetched again from their publishers' servers when due, at most once a day each and 5 to 25 per pass, with no
  click for each page. If a local AI model is running, changes to laws in one of the app's languages are then
  summarised, up to five per pass. This only happens once you are online (the one consent
  popup), never in airplane mode, and through the same robots-respecting fetcher as everything else. Untick it to
  stop the background check; **Track changes now** in Governments → Law still works.

**B. Manual ingest.**

- **Ingest a source's RSS feed** — pick a source, click **Fetch feed**.
- **…or ingest a single article URL** — paste a URL, click **Ingest URL**.

Either way the result line shows a tally: stored, duplicates skipped, blocked by
robots, etc. Fetching is always ethical (robots fail-closed, rate-limited).

### 3.3 Sources *(in Settings → Advanced → Sources)*

> **Where it lives now.** Like Collect, the source catalog moved into **Settings →
> Advanced → Sources** (content-first). The controls are unchanged.

**What it's for:** registering and curating the outlets you gather from.

- **Add a source:** Name, Domain, RSS URL, Tags → **Add source**. Or **Seed
  starter sources** to register the curated public-interest set.
- **Manage sources (table):** filter by search text, country, language, type, tag,
  and enabled-state. Columns are **sortable** (Name, Domain, Type, Country, Lang,
  Priority, Articles). Inline you can change **Priority** (1–3), toggle **Enabled**,
  and **Delete** (with confirmation). Paginated, with a `N source(s)` count.
- **Import / Export (CSV):** **Export all (CSV)**, **Download template**, and
  **Import CSV**. Columns: `name`, `domain` (required), plus `rss_url`,
  `source_type`, `country` (2-letter), `language`, `region`, `tags`
  (comma-separated), `priority` (1–3), `rate_limit_ms`, `enabled`,
  `reliability_score` (1–10). Import **upserts by domain** — new rows created,
  existing updated — and **bad rows are reported, not silently dropped**.

#### Source qualification — the admission gate

**Enabling a source is not enough on its own** — a source is only ever *scraped* once
it has been **qualified**. Every source carries one of three categorical stamps, never
a quality score:

- **unqualified** — not yet judged (the default for a discovered, cited or hand-added
  source);
- **qualified** — passed a small trial fetch that checked *extraction validity* (real
  prose vs a broken/junk scrape, e.g. a nav-menu page or a paywall wall) — it now
  joins regular collection;
- **disqualified** — the trial's extracted pages looked structurally broken, not
  merely "boring" or terse (style is never judged, only whether real article text
  came back at all).

**The curated catalogue that ships with the app is qualified from the start** (maintainer
ruling 2026-09-10). Its rows — the hand-vetted news, spectrum, markets and law catalogues —
carry a stamp whose *basis* is the catalogue itself, shown in the source's provenance panel
as **qualified · by catalogue**, and they join collection on day one instead of waiting
their turn behind the discovery backlog. The stamp is not a measurement and never reads as
one: it is re-checked on the **same three-month clock as every qualified source** (below),
a failed re-check disqualifies the source exactly like any other, a verdict this instance
has already reached is never overwritten by it, and the qualification export counts such
rows apart and never ships them as earned verdicts. Discovered, cited and hand-added
sources still pass the trial.

A **background job runs a few of these trial checks automatically on every online
collection pass** (a bounded, consented, networked "few-article" fetch — refused
under airplane mode, exactly like any other network action). On a fresh install with
many newly-seeded/discovered sources, that trickle can leave a real backlog: **Settings
→ Sources → "Source qualification"** shows the panel and a **"Qualify the backlog"**
button that runs the *same* judging in bulk, as a cancellable task-manager job, to
catch up faster.

**The qualification queue** (Advanced → Quality gates) shows what the next passes will
judge, in order: **new sources first** (never judged, or tried without enough articles
yet), then the sources whose re-check is due. A new source is always more urgent than a
re-check (ruling R94). The panel also says how many qualified sources are waiting and when
the next one joins the queue.

**How many sources a pass judges** grows with the machine (ruling R95): the number in
Settings → Advanced → Quality gates (*Sources to judge each collection pass*) and the scheduler's
*qualification re-checks per pass* (set through the scheduler configuration, `PUT /api/scheduler/config`;
there is no Settings control for it) are a minimum, and while *qualification budget auto* is on (the default) each pass judges as many
new sources and re-checks as the machine's memory and cores carry, with no fixed ceiling. A
setting below the defaults, or 0, is kept as given; switching auto off pins the numbers
exactly. Each candidate is judged on its newest articles, as many as the memory available can
hold (at least 2,000), and the pass says how many candidates that bound applied to.

**On a small machine** (less memory than the app's scan floor), a pass judges candidates
against a **sample of the newest 20,000 articles** instead of the whole corpus, and the
verdict records that it was sampled (ruling R93). Before this, such machines skipped every
pass silently and no source was ever qualified. If even the sample does not fit, the pass
says so and does not start.

A **disqualified source gets a second chance** — it is never deleted, and the clock
(never a re-import or a fresh citation) is the only thing that re-triggers a re-check:
1 month after the first disqualification, doubling toward a 6-month cap (1 → 2 → 4 →
6), resetting the moment a re-check passes. **This is why a newly-added or
recently-disqualified source can sit enabled-but-unscraped for anywhere up to six
months** without collecting anything — check its row's qualification pill (below) if a
source you added seems to never contribute articles.

**Where the qualification count went:** the Library tile that used to read a single
"Sources" figure is now **three honest, non-overlapping figures** — *Sources
(collecting)* (enabled **and** qualified), *Sources awaiting qualification (enabled)*,
and *Discovered candidates* (still disabled — see below) — because blending them into
one number made a machine-grown discovery backlog of tens of thousands of candidates
read as if the app were already gathering from all of them.

**Sources and candidates, everywhere a count is shown (R773):** a *source* is a site the
app has collected from, or one collection may take now (enabled **and** qualified). A
*candidate not yet checked* is a site the app found or was given but has not judged yet: it
is not collected from and is not counted as a source. Country coverage, the regional floors,
the map, the per-country table, the simple view and the diagnostics files count sources only
and show the candidates as their own figure beside them, so a country reached only by
unchecked discovery finds reads as **not covered**. Sites judged and refused, or switched
off, that never gave an article are in neither figure; the Library tiles list them.

#### Re-verification — a stamp does not last forever

A verdict is a measurement, and a measurement ages. **A qualified stamp is re-checked
about every three months** (ruling R94, 2026-09-29) (the scheduler's `qualification_recheck_per_pass` setting, API only; 0
turns re-verification off). The re-check is a flat interval, not the disqualified
ladder's doubling — doubling encodes diminishing hope after repeated failure and means
nothing after a success.

**What a re-check can and cannot see, stated plainly:** it judges a source on its whole
stored history, so it catches a source that is *broadly* broken, and it will **not**
notice a source that went bad recently if years of good articles outweigh the recent
ones. Its real value is different and worth knowing about: a source admitted very early,
on only one or two articles, was judged when there was not yet enough of a corpus to
compare it against — the re-check is the first time it is measured against a real
baseline.

Re-checks have their **own** budget, separate from the one that admits new candidates.
That is not a detail: while they shared a budget, an install with a large backlog of
unexamined sources spent every slot on new candidates, and no re-check — including the
disqualified second chance described above — ever actually ran.

#### Verdicts travel: backups, and a fresh install

Qualification work done on one instance is **not lost when you move or merge corpora**.

- **Importing a backup** carries its verdicts. A source the incoming corpus judged
  arrives judged. A source *this* instance has never judged **adopts** the incoming
  verdict — in both directions, so a source another instance found broken does not
  quietly re-enter the trial queue here. A verdict *this* instance reached always wins:
  an imported corpus can never overturn your own machine's judgement, in either
  direction.
  The catalogue's own starting stamp is not such a verdict: an imported *measured* verdict
  replaces it. When a source still carrying only the catalogue's stamp has a newer imported
  judgement of *disqualified*, the next start withdraws it from collection and lists it in the
  diagnostics; where your own machine's verdict disagrees with the import, yours is kept and the
  source is re-checked early by your own qualification pass.
- **A fresh install starts from what earlier instances measured.** The app ships
  `configs/source_qualification.yml`, a generated list of verdicts, and adopts them at
  first boot onto sources it has never judged. A source **absent** from that file simply
  ships unqualified and is judged by the install's own first qualification pass, exactly
  as before the file existed — so the shipped catalog is effectively two lists: the
  sources already qualified by the app, and the ones still to be.

An adopted verdict is recorded as **inherited**, not as something this machine measured,
and it keeps the date it was originally reached — so nothing ever reads as though your
install measured it. What starts fresh is your machine's own re-check clock: it runs from
the day you adopted the verdict, not the day someone else earned it. A first download is
therefore quiet, which is the point — a shipped catalog is always older than the three-month
interval by the time it reaches you, so clocking on the original date would have every
fresh install re-qualify the whole catalog on day one, which is exactly the work the
shipped file exists to save.

That trade is deliberate and has a cost worth stating: the freshness of the shipped
catalog is no longer something each install re-establishes for itself. It is
re-established when a new version ships an overlay re-cut from instances that *have* done
the re-verification. The export below reports how old its verdicts are, so that staleness
is visible rather than silent.

#### Contributing your instance's verdicts back

`GET /api/diagnostics/source-qualification-export` reports what your instance knows about
its shipped sources — how many are qualified, how many disqualified, how many still
pending — and `?fmt=yaml` returns that same list as the overlay file itself.
In that list a disqualified row's `criteria_version` is the version its disqualifying attempt
was really recorded under (null when none was recorded, and reading the file then falls back
to the file's own version; `other` when the stored value is not shaped like a version), and
its `failing_criteria` names the criteria that attempt stored as failed (null when there is
no such attempt, an empty list when it stored none as failed, and names this version does not
know are left out).
`scripts/merge_source_qualification.py` combines exports from several instances into one.

If you already collected **all-diagnostics bundles** from those instances, you do not need
to go back and re-export: the bundle carries that same export as a member, and
`--from-bundle` reads it straight out of the zip. The two routes are interchangeable and
mix freely in one run:

```
python scripts/merge_source_qualification.py laptop-export.json \
    --from-bundle oo-all-diagnostics-desktop.zip \
    --from-bundle oo-all-diagnostics-server.zip
```

The printed report says how many instances it merged and by which route. A bundle whose
export member did not complete is named, with the reason that instance recorded — it is
never quietly skipped, because an overlay you believe rests on three instances and
actually rests on two is worse than an error.

Two things it deliberately will not do. It never **resolves a disagreement**: if one
instance qualified a domain another disqualified, that is reported for a human to look
at, because auto-picking a winner would ship a verdict nobody reviewed to every install.
And it never counts an **inherited** verdict as corroboration — importing one backup into
eight machines is one measurement seen eight times, not eight measurements.

#### Discovery trail & qualified-citations tally

Click a source's row to **expand its discovery trail**: **where it was found**
(the citation channel, the catalog, Wikipedia references, …) and, for a
citation-discovered source, the **first article that cited it** (with a link to both
the article and the citing source). Beside it, a **qualified-citations tally** counts
the domains *this* source itself cites, split into **qualified / disqualified /
pending / not registered** — each number is clickable and expands to the exact list.

This is a **descriptive fact, never a verdict on either source** — citing a
disqualified domain is not guilt (a healthy outlet routinely links companies,
platforms, or broken pages it is merely *reporting on*), and citing many qualified
domains is not an endorsement either (a wire service gets cited by everyone; a
laundering hub can cite reputable sources on purpose). Read it as a lead to
investigate, the same way every other measured signal in this app is a lead, not a
score.

#### Languages we can't yet analyse — disabled by default (kept)

The keyword/analytics engine can only **manage** languages for which a *stoplist*
exists and whose script is **space-segmented**. The authoritative list lives in one
module — [`src/analytics/managed.py`](../src/analytics/managed.py) (`MANAGED_LANGUAGES`)
— which both the source-gating and the in-app engine report read, so the manual can't
drift from the code. As of that module the managed set is: **en, fr, de, es, it, pt, nl,
ru, ar, hu, id, sv, da, nb, no, pl, sr, sl, el, bg, hi, bn, fa, ur, uk, ro, cs, sk, ca,
sw, az, et, tr, fi, bs, hr**. A language **not** in that set still *tokenises*, but its
function words ("the/of/and" equivalents) leak in as false keywords. **ja and th are
unsegmented** unless the optional `[segmentation]` extra is installed — they have no
inter-word spaces, so without a segmenter keyword extraction is broken outright regardless
of any stoplist. **zh** was in the same position until jieba became a core dependency in
0.4; it is segmented, and therefore managed, on every install.

Scraping material in those languages therefore produces **junk keywords** that:

- **pollute the analytics** — false keywords skew associations, trends and
  super-groups, and
- **inflate the corpus** — every aggregation (Insights, Groups, the mind-map) pays
  the cost of hundreds of thousands of meaningless rows, which is a real
  performance drag on large corpora.

So, by design: **a new source in an unmanaged language is seeded *disabled***. It is
**kept** (never deleted) and fully **re-enablable** — you can still read those
outlets, and the moment a stoplist for their language is added, you flip them back
on. This is an honest trade-off: we would rather *not gather* what we would *mangle*
than present unreliable analytics. An **explicit** `enabled: true` in a CSV import
always wins (your curation is respected), and a source whose language is **unknown**
stays enabled (we never disable what we can't classify).

**To apply this to an existing corpus:** Settings → Advanced → Sources shows how many enabled
sources are in unmanaged languages (and which) and offers **"Disable sources in
languages we can't analyse yet"** — a reversible bulk action that disables them
(kept). Re-enable any of them at any time from the sources table.

### 3.4 Library

*(Called **Database** before 0.05.)*

**What it's for:** an honest look at what you actually hold, and how widely your
sources reach.

- **Database stats:** live, animated counts (articles, sources, unique domains,
  …), plus the backend and the **on-disk size and path** of the database. Every
  figure is a real count or byte size — nothing estimated.
- **World coverage:** how many countries your source catalog reaches, scored
  against ISO 3166 — `covered/total countries`, `coverage %`, count *not* covered,
  and count "thin" (below threshold). Countries are stored as lowercase ISO-2
  codes and **displayed by their full names** (one conversion layer,
  `src/catalog/countries.py`). A **Regional balance** block compares each
  continent's sources and covered countries against the working floors in
  `configs/catalog_targets.yml` (clearly labelled aspirations, drafted from the
  real catalog shape), plus a top-country **concentration guard** — the 0.0.9
  de-US-centring metric. The table lists each country with its region, source
  count and **topic-keyword pills** (from source tags). **Click a country or a
  keyword** to jump to Sources filtered to exactly those sources. A gap report
  names the countries with no source yet. The panel refreshes live (no Refresh
  button needed); the same metric is available offline via
  `python scripts/catalog_coverage_report.py`.

### 3.5 Markets

**What it's for:** tracking **real** commodity / currency / energy prices and
relating them to news volume.

- **Market trends dashboard:** a card per price series — symbol, % change, latest
  price (currency/unit), point count, and a mini sparkline. A **time-range** control
  — From/To date fields, a draggable range bar, and quick presets (1M · 6M · 1Y ·
  5Y · All) — reshapes every card by an exact start/end window (not a fixed list of
  scales); the full series is always drawn at full resolution within it, never
  thinned. Click a card for a full chart plus
  a **price↔news correlation** (real Pearson/Spearman coefficient, p-value and
  sample size — never a guessed number). The curated official feeds **update
  automatically in the background** while you're online (there is no Load/refresh
  button); the board also has **category subtabs**, a **Cards/Families** view toggle, a
  **Compare** overlay (with an Absolute/Indexed/Log scale toggle) and a shared time axis.
- **Configure data sources** (collapsible — most users won't need it):
  - **Official price feeds** (FRED, which carries the **World Bank "Pink Sheet"**
    and **EIA** series): one-click **Import**, plus **Chart**.
  - **Price-extraction rules:** add a rule (Source, Symbol, Label, Page URL, **CSS
    selector**, optional attribute/regex, currency, unit, market). The golden rule:
    **a number is stored only where your selector actually lands on one — never
    guessed.** Use **Test** to fetch the page once and see the exact value found, or
    the exact reason it didn't match, before relying on it.
  - **Custom feed (any CSV URL):** point at any CSV (default mapping is column 1 =
    date, column 2 = value, the FRED convention); missing values are skipped, never
    stored as zero.

See [`docs/USER_MANUAL.md`](USER_MANUAL.md) for the full extraction-rule reference.

### 3.5a Indices

**What it's for:** world stock-market **indices** (S&P 500, NASDAQ, Dow Jones,
VIX, Nikkei 225 …) — kept **separate from Commodities**, because an index is an
index, not a commodity.

- A board of index series with the same detailed, full-resolution charts as
  Commodities (category subtabs, tag filter, Compare overlay, Families view, a shared
  time axis). The curated official feeds (FRED, Stooq) **update automatically in the
  background** while you're online — there is no Import/refresh button.
- Each feed carries an **honest per-feed verdict** when it can't be fetched —
  *refused* ≠ *robots-disallowed* ≠ *dead series* ≠ *unreachable* ≠ *offline* — so
  a blocked feed degrades loudly instead of showing a fake number. Over Tor some
  feeds are blocked by the host; the verdict says exactly that (see §5.5).

### 3.6 Insights

**What it's for:** keyword & entity analytics over the **text of ingested
articles**. *(Requires the `[analysis]` extra; real named-entity recognition is
opt-in via the spaCy `[nlp]` extra.)*

- **Status & indexing:** a pill shows `indexed/total articles · keywords (entities)
  · mentions · remaining`. **Indexing is automatic** — it follows ingest, and when you
  open Insights a silent background top-up clears any leftover backlog (the "remaining"
  count ticks down to 0 on its own). There is **no "Index corpus" button** — it was
  removed in favour of auto-indexing. People, organisations and places are kept as
  single units; indexing is resumable and the bar updates live. *(Disable the automatic
  indexing with `OO_NO_INDEX=1`.)*
- Eight sub-tabs:
  - **Explore** — type a keyword or entity (e.g. *inflation*, *Emmanuel Macron*,
    *Rio Tinto*) to get: a **trend** line over time; an **associations mind-map**
    (PMI-ranked co-occurring terms — edge width = co-occurrence, distance =
    strength; click a node to recenter); a **framing** table (how each outlet's
    tone differs, via VADER, with the terms it emphasises); and **in-context**
    snippets with source/place/date links.
  - **Trends** — **Rising** (keywords growing fastest, recent vs. baseline window) and
    **Top** (most-mentioned), plus three preset windows (24h · week · month) side by
    side, filterable by kind (terms/entities/people/orgs/places) and country. Click any
    term to Explore it; click ✕ to exclude it.
  - **Sources** — trending sources across your corpus.
  - **Families** — keyword families (morphological variants collapsed).
  - **Groups** — super-groups (durable umbrella concepts) and cross-language **rings**
    (a concept and its translations/synonyms), editable.
  - **Map** — the ooMap choropleth over your corpus (the same component as the World-map
    tab).
  - **Convergence** — read-only space-time co-occurrence: articles converging on the same
    **place** within a time window on the mentioned event date. Independence is measured
    by **distinct sources** (a chatty single source can't manufacture one); every cluster
    carries the "co-occurrence, never causation — a prompt to read, not proof" caveat.
  - **Watches** — your saved "if-this-then-watch" conditions: a local FTS query + a
    threshold + a window. When the corpus gains enough new matching articles a **watch
    Lead** appears on Home. Local-only, no notifications, no network, no telemetry;
    create / enable / edit / delete, with a match history. **"New since the watch last
    fired" counts articles added to your library since then.** Once a watch has fired, an
    article updated in place (a Wikipedia page, a law, a hazard or a statistics series that
    changed) keeps its place and is not counted as new, so a revision alone does not fire it
    again. Before its first firing, after its query or filters are edited, or when it came
    from a merged backup (which keeps its earlier firings), every match counts as new. The
    hover on that figure in the card's exact math says the same. A watch that last fired
    before version 0.7.0 kept an older mark, so for it this holds from its first firing in
    0.7.0.

Every figure is a real aggregate with its sample size and a caveat. See
[`docs/USER_MANUAL.md`](USER_MANUAL.md). To tune which keywords appear, use the
[keyword filter in Settings](#39-settings).

### 3.6a World map

**What it's for:** seeing *where* your corpus lives — a **choropleth** ("World
coverage") that shades each country by a measured dimension of your data, with optional
place-, signal- and server-location layers. It is built on one reusable map component
(**ooMap**), and every control lives **inside the map** (the Google-Maps convention):
zoom ＋/－, wheel-zoom, drag-pan, ⛶ enlarge, and the layer/measure pickers.

- **The choropleth measure (in-map picker):** switch what colours the countries between
  **Sources · Articles · Keyword mentions · Mean tone**. Counts use a sequential scale;
  **Mean tone** uses a **diverging** scale (positive ↔ negative around zero) and carries
  the **VADER English-only** caveat plus the scored-article `n` — a country with no
  English-scored article shows "no data", never a fabricated neutral.
- **Honest no-data ≠ zero:** a country with no located data renders a **hatch pattern**
  labelled "no data", visually distinct from a real zero. Small territories the coarse
  outline can't draw appear as **points**; sources with no country are **counted but
  never placed** ("N not mapped").
- **Granularity (in-map toggle):** view by **Country** or aggregate to **Continent**
  (a sum for counts, an `n`-weighted mean for tone — never a mean-of-means; an unknown
  continent is honestly "no data").
- **Places overlay:** turn on **Places** to plot the locations your articles *talk
  about* (from the When/Where/Who extracted at ingest, at a gazetteer coordinate) as
  hollow markers sized by article spread — with the **"Deduced from text, never
  confirmed."** caveat.
- **Signals layer + moment in focus:** turn on **Signals** to plot datable space-time
  events (curated anchors, corpus articles, extracted dates) as kind-coloured points; a
  **moment-in-focus slider** sweeps time (confirmed = filled, future/unconfirmed = a
  dashed ring, fading with distance in time). Click a marker for a detail panel — date,
  place, source, official link, **"Find coverage in your corpus"**, and a **"Near in
  space & time"** list that is explicit that co-occurrence is *"not a connection or a
  cause. You judge."*
- **Server IPs layer:** optionally show the offline-geolocated **server locations** of
  sources — with the honest caveat that this is a CDN edge / anycast host, **not** proof
  of the publisher's true origin (and unavailable over Tor, where the socket is the
  proxy, not the server).
- **Coastlines & borders are bundled:** the country/coastline geometry ships with the app
  (Natural Earth, coarsened) — nothing to build, no borders invented.
- **OpenStreetMap data and streets, with published limits:** once a country's OpenStreetMap
  extract has been **read into the app's map data** (downloading it is not enough: see
  **OpenStreetMap** in Settings), its objects appear on this map, drawn on this
  computer from that data — no tile server, no other host. How much one view draws is capped,
  and the caps are stated, not hidden:
  - up to **8,000 objects** in one view are drawn one by one; more are drawn as **clusters**
    on a 40 by 40 grid, each with its exact count;
  - shapes are thinned to about one screen pixel, and above **60,000 vertices** in one view
    every shape is drawn as its point;
  - zoomed in to a view **0.2 degrees wide or less**, the map draws **streets** from the roads
    read into the map data under the same two caps (8,000 roads, 60,000 vertices). Above either,
    the least important road classes are left out one whole class at a time (paths first,
    motorways last), and the map's status line names each class left out.

  The status line also says how many objects are in view and how many were drawn, with the
  data's extract date and last applied daily update; its hover bubble repeats the caps in
  force. The numbers may be revised after measurement on a modest reference machine; the
  hover always shows the current ones.

Dates a story is *about* also become **per-article date tags**: open an article's offline
reader to see them listed, **confirm or reject** each candidate, or **extract** on demand;
the corpus can then be filtered by a mentioned date (`GET /api/article-dates/by-date`).
The extractor is high-precision: bare years and vague spans are not extracted, but
**anchored relative words** ("yesterday") and **bare weekdays** are.

### 3.6b Agenda

**What it's for:** a calendar of dated events — what's coming, sourced and honest.

- A **month grid** (Monday-start; month/day names in your UI language) is the
  default view, with **Week · Trimester · Semester · Year · Decade · List** views
  alongside (one shared nav bar). Days with events are marked; click a day for the
  details, and click an event title to open it in the corpus.
- **Deduced events (from your articles):** future dates *mentioned* across several
  articles surface as a distinct, filterable **deduced** layer — each entry shows a
  "deduced · never confirmed" pill and the article/source counts, and its title opens
  the exact article set. Counts only, never a verdict.
- **Astronomy, computed locally:** the four principal moon phases (new, first quarter, full, last quarter) and the equinoxes/solstices are
  computed on this machine (Meeus' algorithms, verified against published almanac
  values); each entry states its **method and accuracy** in the hover bubble.
  Seasons are named **hemisphere-honestly** — never a bare "summer".
- **Climate context:** a bundled El Niño / La Niña episode dataset (NOAA CPC ONI
  convention); any entry still awaiting a clearnet cross-check carries a
  verification-pending flag.
- **Movable dates are marked as such** — the app never invents an exact day for an
  event whose date shifts each year.
- **Calendars** (holiday / religious / astronomy iCal sources) are subscribed to in
  **Settings → Agenda**, not here — the tab shows the data, the plumbing lives in
  Settings. They then keep themselves current: while collection is on, new events are
  imported and each feed is re-checked in turn, a few per pass. A feed that fails is
  re-checked after 1 month, then 2, 4 and 6 — **capped, so a feed is never written off
  permanently** — and the per-pass tally is visible in the **task manager's Schedule
  tab**. None of it runs at startup or offline. The ~500-feed **catalogue** itself
  (verdicts, folders of duplicate providers, adding your own `.ics`) is plumbing and
  lives in **Settings → Advanced → Calendar directory**.
- **If the file of imported events is damaged so that none of it can be read** (cut off,
  not valid JSON, or a read error from the disk on Linux or macOS), the Agenda reads it as empty and the log
  says so. Before the next save replaces it (an import, a restore, removing a feed), the app keeps the damaged file once,
  unchanged, as `calendar_feed_imports.json.damaged` in your data folder, for you or a
  recovery tool; a second damage never overwrites that first copy. It is not part of a
  backup. You can remove it yourself at any time. A file with only some damaged entries
  is still read: those entries are left out, the log counts them, and no copy is made. An
  empty file is not copied either: it holds nothing to recover.

### 3.6b Living sources

The **Living sources** tab shows what changed in the sources that keep changing
after you collect them: Wikipedia, law and maps, one subtab each. Everything in it
is read from this machine; nothing is fetched to draw it.

- **Wikipedia:** how many pages the live stream follows, how many changes it
  reported in the last 30 days and **for how many it stored the text** ("2 of 4":
  under a budget it stores some and counts the rest), the point up to which every
  feed was read without a break, and any gaps it knows it missed. Below that, each
  change newest first; **Show diff** opens the diff stored when the change arrived.
  A change that was only counted says so and has no diff. The pages you track by
  hand (Settings → Wikipedia) are listed too: pick one to read its tracked
  revisions. Each version at either end of the comparison has its own **Add to
  corpus**: it adds that exact version as its own article, dated when the wiki made
  it, and says so when your corpus already holds it or the same words. A version
  whose text was not stored cannot be added, and its button says why. This is how a
  revision **Track now** stored reaches your corpus, since search does not read them
  yet. When the **page walk** is on (below), a *Page walk* group says what it
  is doing (walking; paused, and why; or waiting out a refusal from the wiki) and,
  per edition, the pages it has listed **of the edition's own article count**
  ("1 234 000 of 2 700 000"). That is two counts, never a percentage: each edition
  counts its articles its own way, so the first number can pass the second. When
  fetching the **other changed pages** is on (below), an *Other changed pages* group
  (above the walk's) counts the pages holding a text, the changed pages still waiting
  for theirs, the texts fetched and the pages that have since become pages the stream
  follows, per edition too, and says when it stops: at a stated share of the storage
  budget, a proposed default the app shows rather than a ruling.
- **Law:** the documents the law tracker follows, the newest and oldest check, and
  each real change (a re-check that changed nothing is not counted) with its
  stored diff and a link to your local copy.
- **Maps:** your downloaded map regions, which are paused or failed and why, and
  the space they take.

Freshness is shown as dates, never judged: how recent is recent enough depends on
the story. Budgets are shown but set in **Settings → Data & backup**.

### 3.6c Climate

**What it's for:** reading six published climate and Earth records next to your corpus,
each exactly as its publisher released it. The tab has one subtab per dataset:

- **Temperature** — NASA GISTEMP v4: monthly and yearly global temperature
  *anomalies* (differences from the 1951-1980 average, in °C, not temperatures).
- **Sea ice** — NSIDC Sea Ice Index v3: the daily Arctic or Antarctic sea ice extent, in
  million km².
- **El Niño** — NOAA's Oceanic Niño Index: the three-month sea-surface temperature
  anomaly in the Niño 3.4 region of the Pacific.
- **Earthquakes** — the USGS catalogue: earthquakes of magnitude 6.0 and above worldwide,
  counted per month since January 1973, with each month's largest magnitude.
- **Emissions & energy** — Our World in Data: yearly emissions and energy figures by
  country and region, each column keeping its original producer's terms.
- **Weather station** — NOAA GHCN-Daily: daily temperature, precipitation and snow at
  **one** station, chosen by its 11-character id (for example `USW00094728`, New York
  Central Park). One station describes one place, not a region and not the climate.

**How it fetches.** Nothing is downloaded until you ask. Each subtab has its own
**Fetch from the publisher** button (it reads **Update from the publisher** once something
is stored; on **Weather station** you type a station id and press **Fetch station**, then
**Update this station**), which names the server it contacts. It passes the same consent popup as every
other network action and is refused while airplane mode is on. The fetch runs in the
background; the task manager shows it. Reading what is already stored makes no network
call.

**What you can rely on.** Each subtab names its source, its licence, its method and when
this machine last fetched it. A new fetch stores only values that are new or that the
publisher revised: earlier values stay readable, and periods the publisher stopped serving
are counted, never deleted. An empty cell is a published gap, never a zero. Nothing here is
a forecast, a score or a risk rating.

### 3.6d Observatory

**What it's for:** seeing your whole corpus at once, drawn as a night sky. Each
**galaxy** is a group of related keywords; each wedge of the circle is one of twelve topic
domains.

- **Angle** carries the domain only. Where a galaxy sits inside its wedge is a stable
  hash, so it stays put between visits and means nothing in itself.
- **Distance from the centre** carries the one measure you choose, with labelled rings.
  **Star size** is drawn as area (mentions) and is a secondary cue.
- **Colour** shows language, or the **Trend** lens; it is never the only signal.
  Constellation lines join galaxies that share a member keyword, never galaxies that
  merely look close.
- The **ranked table** under the sky lists every galaxy in full, including the ones the
  sky cannot place. The table is the canonical view; the sky is a second way of reading
  it. A line above it counts what the picture leaves out (galaxies not observed yet, and
  keywords outside every galaxy).
- The same corpus always draws the same sky, so a change you see is a change in your
  data. There is no composite score.

### 3.6e Medical papers

**What it's for:** reading the PubMed records of the medical and scientific papers your
articles link to, beside the news and never mixed into it. **This app never gives medical
advice:** a paper listed here is one your articles cite, not a recommendation.

**Where to find it.** **Settings → Advanced → Medical papers** shows what is kept and holds
the **Fetch from PubMed** button. In an analysis (**Explore**), the **Medical papers** subtab
lists the kept papers that the analysed articles link to, with how many articles cite each.

**How it fetches.** Nothing is downloaded until you press **Fetch from PubMed**. It contacts
one server, `ftp.ncbi.nlm.nih.gov`, and reads NLM's PubMed *update files* (7 per run by
default, at most 30), each tens of megabytes. It passes the same consent popup as every
other network action, is refused while airplane mode is on, and runs in the background; the
task manager shows it. **Cancel** there ends the run after the file under way; turning
airplane mode on ends a download at once. No paper identifier is ever sent to NCBI.

**What is kept.** Each file is read whole and checked against NLM's checksum. Only the
records your articles cite (through a PubMed, PMC or DOI link) are kept, in their own file, `medical.db`; the rest is discarded and never written to disk. A backup
carries `medical.db`, and every kept record can also be fetched again.

**What you can rely on.** Each paper shows the class its record states: **Journal record**
(peer review is the journal's claim; this app does not check it), **Preprint** (not peer
reviewed) or **Retracted**. An erratum, an expression of concern, a retraction notice and a
record withdrawn from PubMed each get their own badge. Update files carry only the papers
NLM revised recently, so most papers your articles cite will **not be found yet**: their
count is shown, and a paper not found here is not missing from PubMed.

**Retraction check with Crossref.** The update files carry only recent revisions, so a
paper retracted years ago can read here as a plain journal record. Under the PubMed
button, **Check retractions with Crossref** asks `api.crossref.org` whether the papers kept
here were retracted or corrected; Crossref lists the notices publishers and Retraction
Watch report to it. **What leaves your computer:** the DOIs of the papers kept here (they
show which papers your articles cite), one request each, 200 per run by default and at
most 1,000; Crossref also sees this computer's internet address and the time of each
request. No key, no name and no contact detail is sent. The check passes the consent popup
and is refused while airplane mode is on. Each paper then shows Crossref's answer beside
the class its PubMed record states, never in its place: a retraction listed, another
notice listed, none listed, or not in Crossref. *None listed* is what Crossref held that
day, not proof the paper stands, and a paper never checked reads *not checked*, never *not
retracted*. When Crossref's answer changes, the earlier answer is kept with its date.

### 3.7 Wikipedia *(in Settings → Wikipedia)*

> **Where it lives now.** Wikipedia change-tracking and the offline-dump tools moved
> into **Settings → Wikipedia** (content-first); the watched pages still surface in
> general search and analysis like any article. The controls are unchanged.

**What it's for:** watching specific Wikipedia pages and **flagging suspicious
edits** — the *edits* are the data, not a copy of the article.

- Add a page to watch by **Edition** (language code, e.g. `en`, `fr`, `ar`),
  **Article title**, and an optional **Watchlist** label. The app stores **one
  baseline snapshot**, then only **diffs/deltas** of each new edit — so cosmetic
  changes cost almost nothing.
- **Track now** (optionally **using ORES scores**) pulls new revisions and flags
  large or suspicious ones: big size deltas, revert/blank tags, anonymous edits,
  edit bursts, and — if enabled — ORES damaging/good-faith ML scores. Candidates
  are *surfaced for you to judge*; nothing is labelled "disinformation."
- **Flagged changes** lists edits (When · Edition · Page · Editor · Δ bytes ·
  Reasons · ORES), with a **Diff** viewer and a **live** link to Wikipedia.
  Filter by *flagged only* and by edition.

**Watched pages are corpus articles (the living-source choices, stated):**
every page you watch also joins your corpus as an article under a per-edition
source ("Wikipedia (en)"), so it appears in **general search, keywords and
When×Where×Who like any other article**. The choices the app makes for you,
visibly: (1) what search and analytics see is always the **newest version**
the tracker has fetched, and the exact revision id it corresponds to is
recorded; (2) the **full text of every tracked revision is stored on this
machine** — past versions stay exactly reconstructable (version-anchored
analytics, no diff replay), at the honest cost of storage growing with edit
activity; (3) the analyzed text is wikitext reduced to plain text — never
passed off as the rendered article. Everything stays local; the change
history remains available per page, and the **Living sources** tab shows it
([3.6b](#36b-living-sources)).

**The lane's storage budget (150 GB by default, yours to lower):** the Wikipedia lane
stops storing text at the total you set in the first-run wizard (or in **Settings →
Storage**, beside the arithmetic against this machine's free disk). The default is
**150 GB** since the 2026-09-29 ruling, up from 20 GB; lower it to 20 GB, or to anything
down to 1 GB, if the disk is small. An install that already went through the wizard
keeps the number it agreed to; one that never saw the wizard follows the new default
until you set your own.

**The page walk (off unless you switch it on):** the live stream only ever hears
about pages someone edits, so most of an encyclopedia never reaches it. Ticking
**Also walk every article title** (Settings → Wikipedia, under *The live edit
stream*) lists every article of the editions you chose, 50 titles a request, one
request at a time, between the stream's own reads, for several days. It keeps each
page's title, size, newest revision and Wikidata id, never its text, inside the same
storage budget, and it is never turned into a page the stream follows in full. It
runs only while the live stream runs, on the same connection: airplane mode, or
protected mode with no usable proxy, makes it **wait** (it never goes direct), and a
wiki that asks it to slow down is asked again after a pause that doubles up to an
hour. A restart resumes each edition where it stopped. Its progress is in **Living
sources** and in the task manager.

**Why the walk can wait behind the stream's first drain.** The stream stores what it heard in
a drain every 30 seconds; the search index, the fetch of other changed pages and the walk run
in the time *after* each drain. A drain fetches the text of the followed pages that changed,
and behind a backlog (a stream resumed hours back) that is thousands of polite requests, so the
drain now has a **20-second bound for fetching texts**, shared out between the editions
(the first edition rotates each drain). Every change is still recorded; a text not reached in
time is counted as *deferred* and **a later drain fetches it**: pages never stored first, then
the longest-unchecked (up to 200 pages per edition per drain; `text_backlog` in the drain's
report says how many the catch-up *found* waiting, which is not the same as fetched). Those pages
are tried before the edition's newest changes within its time share. A page that failed or was
refused is left alone by the catch-up for 5 minutes, so one the service keeps refusing is not
asked for every 30 seconds. The client
makes one request a second, so a drain fetches about twenty texts: behind thousands of deferred
texts the catch-up takes hours, not one drain. The bound limits when a fetch may *start*: one
already under way finishes first (each connect or read waits up to 30 seconds), so a drain can
run somewhat past 20 seconds. While the page walk is on, it keeps 30% of the idle time, so the fetch of other changed pages
cannot use all of it. The status (`/api/scheduler/status`, the `wiki_lane.service.drain`
block) says where the drain is: the stage (`hot-sets` or `feeds`), the edition, how long it has
been in this drain, and how many drains failed in a row and why.

**Reading the W in the top bar.** The W is the **stream's** switch, not the walk's: the
walk is the tick box above, and it runs only while the stream does. The small mark in the
W's corner says what the stream is doing by shape: a solid dot is connected and receiving;
a ring is *chosen but not connected* (airplane mode holds it, or it has not started in this
session); a ring with a dot is connecting and failing, retrying on its own; a dash is paused;
a cross is stopped. Hover it for the words, including whether the page walk is on. A click
on a ring **starts** the stream (you confirm going online once); a click on a dot or a ring
with a dot **pauses** it; Shift+click stops it. Settings → Wikipedia shows the same two lines
in words above the editions. Both repaint when you go online or offline, and when you tick
or untick the walk.

**The other changed pages (off unless you switch it on):** the live stream stores
the text of the pages it follows and only counts the changes it reports on every
other page. Ticking **Also fetch the text of other changed pages** (Settings →
Wikipedia, beside the walk's box) fetches the newest text of those other pages too,
50 pages a request, the page that has waited longest first. A page edited ten times
while it waited costs one fetch, of where it stands now. The app keeps each page's
**latest and previous** text, and a page deleted later keeps the text it had. These
texts **stay in the lane's own file, not in your corpus**; the search box finds them
(see *Searching what the lane holds*, below). They stop when the lane file holds **90% of its storage budget**, so the
rest stays for the pages the stream follows; that share is a proposed default, not a
ruling, and Living sources shows it. It runs only while the live stream runs, on the
same connection and with the same waits as the walk: airplane mode, or protected
mode with no usable proxy, makes it wait (it never goes direct), and a wiki that asks
it to slow down is asked again after a pause that doubles up to an hour.

**A crash or an update does not lose the run.** Everything the lane stores is written in
small all-or-nothing steps, so a crash (or killing the app) loses at most the step in progress; the
walk resumes from its bookmark and the stream from the last position it stored. What does
stop is the lane itself: the app always starts **offline**, so after a restart nothing is
fetched until you go online again with the airplane button, which resumes the run if it was on and leaves it off if it was off (Home shows a line while the run waits). Nothing is lost while it waits
(the stream's own history reaches back about a week). Living sources → Wikipedia → Live
stream shows **Run so far** (hours in which this install stored or requested something,
counted across restarts, with the number of stops) and, when the lane has gone quiet, a
**Stopped** line with how long and since when. The same figures ride the soak-window
report as `wiki_lane.run`. A stop says the lane showed no sign of life for three or more
hours, not why: a crash, an update, airplane mode and a closed app look the same.

**Searching what the lane holds:** the lane keeps a search index of the texts it
holds, in the same file and inside the same storage budget. A changed page's
**latest** text is indexed in full, title included. Every **older version** (a
changed page's previous text, and each version of a page the stream follows except
the newest, which is already your corpus article) is indexed by the **lines a later
edit removed**: the rest of it is in the newer version, where it is already found.
So a search whose words sit partly in kept lines and partly in removed ones finds
neither version, and every list of these hits says so. The index is built while the
live stream runs, before the fetches and for at most half of their idle time, and
a search says how many texts are still waiting for it; a text that cannot be read
is set aside and tried again when the lane next starts. Chinese, Japanese and
Arabic are split and folded exactly as in your corpus's own index, and Hindi and
Bengali words stay whole. In the search box (Ctrl/⌘-K) these hits are listed under
**Wikipedia texts held on this machine**, beside your corpus's hits and never ranked
into them, each naming its edition, which text it is (a changed page's latest or
previous text, or an earlier version of a page the stream follows) and its date.
Opening one shows that version's text, where it is kept and its full address on
Wikipedia; **Add to corpus** adds that exact version as its own article, dated when
the wiki made it, and says so when your corpus already holds it or the same words
instead of storing them twice. Nothing from the lane reaches your corpus otherwise.
The **Explore** page lists the same hits in a section of their own below your
corpus's results, each with the passage that matched and its own **Add to corpus**
button. Above them it says what was searched: only the texts the Wikipedia lane
holds on this machine, never Wikipedia itself, with the pages and editions they come
from, how many texts are still waiting for the index, and whether fetching other
changed pages is off. So an empty list means the lane's texts do not contain your
words, not that Wikipedia does not. The versions **Track now** (Settings → Wikipedia)
stores for watched pages are in this search too: they stay in your corpus's database,
and the lane's index, in its own file, reads them the same way (each older version by
the lines the next stored version removed, the newest in full unless your corpus
article already is that version). They are found under the same heading, marked as
stored by the page tracker, and **Add to corpus** adds that exact version like any
other; the search says how many tracked pages it read. A page you both follow and track can
list a version once for each store: the two stores are read separately, and neither depends on
the other. Downloaded dumps are not in this search: their text
is found in the search box's Wikipedia group. A query reads the same way in both lists (`salt*`,
`NEAR(salt works, 5)`, `title:salt`), but the filters that describe articles (the
Source, Language and Time boxes, and `source:`, `author:`, `url:`, `tag:` and
`title:=`) do not reach these texts, and the section says so whenever one is set.
Exports, the analysis window and the bulk actions work on your corpus; a Wikipedia
text joins them once you add it.

**One item across editions, and the most-viewed pages** (Living sources → Wikipedia, at the
bottom). Two views that only read what this machine already holds; neither fetches.
*One item across editions*: type a Wikidata item (Q42) or press one of the suggestions (the
items whose pages the stream recorded the most changes for this week) and a table shows, for
each edition you follow, that edition's page, its **size in bytes of wikitext** (read once,
when the page walk reached the page), when it was read, and the **changes this machine
recorded in the last seven days**. An edition with no page says why: the walk has not run
for it, has not finished it (and how far it got, so the item may be there), or finished it
and found none. The change count is what the live stream recorded on this machine; for an edition it has
recorded nothing for, it reads "unknown", because that is not the same as zero. The bar beside a size is that size over the largest on screen,
from zero; nothing else is computed, and the editions are separate articles, not
translations. The page walk is off until you switch it on (Settings → Wikipedia), so on an
instance that has not walked there is nothing to compare yet and the table says so.
*Most-viewed pages beside your corpus*: the source's own list of the most-viewed pages of its
latest day (rank and view count as it gave them; the first fifty rows are kept), each beside
the number of articles in **your corpus** that mention the title as a phrase, published that
UTC day and in the seven days ending on it. It is **one day, not a series**: the list is
overwritten every day and no per-page view history is kept. The counts are your corpus's,
which is what this machine collected, not the press; a title can be ambiguous or written
differently in another language; Wikipedia-sourced and quarantined articles are not counted;
a row the count did not reach in its time limit, or whose title has no words the search index can match (a bare "-"), reads "not counted", with the reason in its hover; the suggestions read only the week's 400 most-changed pages. The two numbers sit side
by side and are never combined.

Heavy **offline full-text baselines** (whole-edition dumps) are *separate* and live
in **Settings → Wikipedia** — you don't need them for change-tracking. See
[`docs/USER_MANUAL.md`](USER_MANUAL.md).

**Reading a downloaded dump (offline):** new dump downloads use the
*multistream* form, and the small companion index downloads with them — that
pair makes the dump seekable. In **Settings → Wikipedia → Read a page from a
downloaded dump**, pick a ready edition, type a page title, and the app scans
the index, decompresses one small block at its byte offset, and shows the
page's **raw wikitext** — entirely on this machine, with the scan stats shown.
What you read is a *snapshot as of the dump date*, not the live article; a
case-insensitive title match is offered and labelled. Older single-stream
files can't be random-accessed — the app says so and suggests a re-download.
The dump **language list is limited to the app's languages** (the 12 interface
languages plus the corpus languages the analyzers support); the watched-pages
edition picker above keeps the full list.

### 3.7a Governments

**What it's for:** the **Governments** sidebar tab (the code anchor stays `law`, the
label is "Governments") gathers per-country official data and tracks how the **law**
changes. It has six subtabs:

- **Countries** — per-country **official statistics** from the World Bank (GDP,
  population, life expectancy, labour, public finance + common indices). **Load standard
  country data** fetches them (online, consent-gated). Each value is a producer's
  published figure, **never a credibility score**; a **missing value is a published gap,
  not zero**; producers are shown, **never averaged**. Every figure carries its unit, and
  each indicator's hover explains what it measures — two that read as errors and are not:
  mobile subscriptions can exceed 100 per 100 people (people hold several SIMs) and gross
  school enrollment can exceed 100% (it counts repeaters and over-age pupils).
- **Compare** — two countries side by side, every indicator as an aligned row. This is a
  **display**, not a calculation: it shows each country's own latest published figure and
  the year it belongs to, and where one country has no figure the cell reads as a **gap**.
  It never subtracts, ranks or scores the pair — the comparison is yours to make.
- **Groups** — aggregates and blocs, in two **lenses** you switch between:
  - *Published* shows the aggregates the producer itself publishes (the World Bank's
    "High income", "Sub-Saharan Africa", "European Union" and so on). A curated shortlist
    opens first; **Show all** expands to the full set. These are the producer's own
    figures, not ours. **World Bank regions are not continents** — "Sub-Saharan Africa"
    excludes Egypt, Libya, Tunisia, Algeria and Morocco, which sit in its Middle East &
    North Africa region, so this lens has **no continental-Africa figure at all** and says
    so rather than assembling one that would look official.
  - *Computed* aggregates member countries ourselves, and shows **several strategies side
    by side** (population-weighted mean, simple mean, GDP-weighted, median, and a total
    where one is meaningful) so you can see how much the answer depends on the method
    rather than being handed one number. Nothing is ranked and no strategy is called
    best. A **total** is offered only for indicators where summing means something
    (population, GDP, labour force); for a percentage, a rate or a life expectancy it is
    **refused with the reason shown**, because adding up percentages produces a number no
    one measured. Every figure states its **coverage** and its **spread** (min/max/n) —
    a bloc headline hiding a ten-fold range is true and misleading, so the range travels
    with it. Where members are missing the aggregate is **refused by default**; you can
    publish anyway, and the result is then labelled partial and names exactly which
    members are missing. Bloc membership changes over time (BRICS was five members until
    2024; the EU lost the UK in 2020), so every bloc figure states the **membership
    vintage** it was computed against, and a bloc whose roster we cannot source yet says
    that plainly instead of showing a figure.
- **Map** — an **ooMap choropleth** of a selectable indicator with a year/history
  selector; click a country to open its detail in the Countries subtab.
- **Law** — follows a **chosen set of official legal documents** (statutes, gazettes, IP
  records) and records how each one changes over time (the *changes are the data*). A **research
  mirror**, never the authoritative source and **not legal advice** — every record links
  back to its official gazette. A worldwide catalog of real official sources
  (`legislation.gov.uk`, EUR-Lex, Légifrance, govinfo, WIPO Lex, USPTO, EPO, …) is seeded
  by default.
  A source in that catalog is not a law that is followed: only the documents in the list are,
  except those marked "not tracked". The screen states, from the stored counts, how many
  documents the list holds (stopped ones included) and for which jurisdictions. The app does not
  yet collect all the laws of a country.
  **Track changes now** fetches the tracked documents through the ethical
  fetcher, storing a baseline then honest **diffs** with a large-change flag; **Flagged
  legal changes** lists them (jurisdiction · title · Δ bytes · reasons) with the diff and
  a link to the official source. The briefing also surfaces a **model-legislation** Lead
  when near-identical text appears across jurisdictions.
  The text of a law published as a PDF is read the same way as an imported PDF (see **PDF documents** in
  Settings), with the same limits, and never by OCR: in a PDF that has text, a page that is only an image is
  missing without a notice, and a wholly scanned PDF is refused with the status "no usable text". When a fetch is refused, nothing from it is stored: the last good copy stays current and no new
  version or change is recorded. If a limit stopped the reading, a page could not be read or the reader stopped
  unexpectedly, the law's status reads "latest fetch not fully read; last good copy kept" with when that fetch was
  made ("latest fetch not fully read; nothing stored yet" when there is no earlier copy); hover it for the reason. An encrypted or damaged PDF reads "other". The four IPCC summaries
  (Settings → Advanced → **IPCC reports**) are read the same way, also without OCR.
- **Statistics** — the producer directory and the raw vintaged figures behind the other
  subtabs, plus **Add series to the corpus** (below).

**Statistics in ordinary search.** A figure nobody can find is not really in your corpus,
so each **series** — one indicator for one country, across every year held — can also be
materialised as an ordinary **Article**. It then travels the normal paths: search finds
"life expectancy France", its words reach trending and Leads, and it appears in the Feed
like anything else, with no special search box to remember. Four things are worth knowing:

- It is **one Article per indicator per country**, not one per revision. A restated 1991
  figure updates the existing Article rather than adding a near-copy, so re-running the
  job costs nothing and adds nothing.
- The Articles are **labelled as what they are** — the source reads "Official statistics
  (World Bank)" and the provenance class is `statistics` — so you can filter them in or
  out of any view, and the coordination checks that look for many outlets repeating one
  another cannot mistake thousands of same-shaped rows for agreement.
- The body deliberately says **only the subject and the figures**, with a **published gap
  shown as a gap**. Repeating the producer's name and the machine series code on every
  one of ~9,800 Articles put "World Bank" at the very top of the whole corpus's keyword
  ranking — scaffolding outranking what your corpus is actually about — so it does not.
- To find them **by producer** rather than by subject, filter on the source or the
  `statistics` tag; to look one up **by series code**, use the Statistics subtab, which
  answers exactly rather than by text match.

Materialising them is a background job you start from **Governments → Statistics**; it is
resumable, cancellable, and does not hold up collection.

### 3.8 Evidence & custody

*(Reached from **Settings → Advanced → Safety** — "Chain of custody" is the panel heading; it left
the sidebar in the content-first rework.)*

**What it's for:** proving — to a sceptical third party, offline — that your corpus
held *this* item, with *this* content, at *this* time, and that the record hasn't
changed since. It is **not** a whistleblower/SecureDrop system; a "source" here is a
news outlet, not a confidential human.

The panel has three parts:

- **Settings & status.** Toggles for **Post-quantum signatures** (add an ML-DSA /
  FIPS-204 signature alongside Ed25519), **OpenTimestamps anchoring** (anchor to
  Bitcoin for independent proof of time), **Auto-log on ingest** (append a signed
  entry on every successful ingest), and a **Default actor** label. Crucially, the
  status always shows the **effective** state, not just your wish: if you enable PQC
  or OpenTimestamps but the supporting library isn't installed, it says *"requested,
  library not installed"* and stays Ed25519-/local-only — **it never shows a green
  light it can't back up.** Key protection is shown too (`aes256gcm-scrypt` when a passphrase is
  held, from `OO_KEY_PASSPHRASE` or the database passphrase; `plaintext-0600` otherwise; and `pkcs8-pbkdf2`
  or `plaintext-0600` with a passphrase held, for a key from before 0.6 that could not be re-wrapped yet,
  which says what its file really holds). When the custody key cannot be used, the status says why (it is encrypted
  and the app holds no passphrase, the passphrase held does not open it, or its file cannot be read as a key), what to
  do, and how many records are waiting. After an encrypted backup is restored into an installation that holds no
  passphrase, its signing keys stay encrypted: the import's result says so, and says which passphrase opens
  each (never the passphrase itself).
- **View & verify chain.** Enter an item id (e.g. `article:42`) to **View chain**
  (sequence, action, actor, time, signature algorithm), **Verify** (re-checks chain
  links, hashes, signatures, timestamps), or **Export bundle** (an
  offline-verifiable file).
- **Anchor Merkle root.** Paste a Merkle root to anchor via the configured provider.

> **Privacy warning shown in-app:** anchoring to a public blockchain publishes a
> hash permanently and reveals your IP/timing to the calendar operators. Prefer
> local + OpenTimestamps over funded on-chain wallets; route via Tor (`HTTPS_PROXY`)
> if you need anonymity; or stay local-only (the default leaks nothing).

**OpenTimestamps and airplane mode.** In OpenTimestamps mode, an ingest entry whose
submission the network kill switch refused (a Stop during collection) is not given a
local-only proof in its place, because that proof would be permanent: the entry is owed,
and written later, marked late, with its anchor. The owed queue has no size limit, and
the end of each collection pass writes at most 200 of it, each entry with up to three
calendar submissions made while the custody log is held for writing. So a large backlog
slows the end of collection passes for a while once you are back online.
While the switch is still engaged, writing owed entries ("Record them, marked late", or
`POST /api/custody/reconcile`) stops at the first refusal and says the kill switch refused
it; the entries stay owed. A gap check alone still answers, and its `drained` block
reports `refused_offline`.

Verify a bundle anywhere, without this app. The checker fails closed: it refuses by name a bundle with no
entries, one cut mid-record, one whose signing key changes with no key-rotation record, one whose entries do not match the signed head its
export carries, and one with no signed head at all (exports made before 0.5.1 carry none: export again). The signed
head commits to every entry's hash, so an entry swapped, added or removed anywhere in the bundle is refused by name. A
bundle from a development build whose head commits only to its count and last entry (an older export format) still
verifies, but the result says plainly that it is the weaker format, and the command line exits 3 rather than 0: in a
one-item bundle any entry but the last could have been swapped for another one signed by the same key (a whole-log
bundle's links still cover each entry). Export it again for the full check. The format is read from the signed head,
never from the bundle's top-level `bundle_format`, which is informational. A
one-item bundle is checked entry by entry, and the result says the links between its entries were not checked.
A verified bundle proves it is consistent and signed by one key, or by a line of keys each handed on to the next by
a key-rotation record. To know the last key is the real signer's (and so that nobody cut the log and re-signed it
whole), compare the printed signer key with one you already know: that comparison, not the tool, is what catches it.

**When the signing key changes.** If the key folder is lost or re-created (after a restore onto a new machine, for
example), the log writes a key-rotation record before the new key signs anything. That record says in plain words
that the previous key was not available, so nothing but the record links the two keys, and a forged tail would
read the same: the checker refuses it unless you pass `--accept-unendorsed-rotation` (or `accept_unendorsed_rotation`
to the route), and then it names the rotation it accepted. A rotation made while the old key is still at hand
(`CustodyLog.rotate_signing_key`) is endorsed: the old key signs the new key and that place in the chain, and the
checker follows it without being asked. An endorsement proves only that whoever held the old key approved the change:
someone who took the old key (from a stolen laptop, say) can endorse a key of their own just as well. A key change with
no record is refused. An unendorsed rotation stays
unendorsed: the old key cannot vouch for it later. There is no button for an endorsed rotation yet; it is a Python
call for now. When a bundle crosses a rotation, its scope line says so, and with `--pin` each stretch of the chain is
held to the key that introduced it: its Ed25519 key, and its post-quantum key where an entry is signed with one. A
stretch whose key-rotation record was written by 0.5.1 or later is held to exactly the identity that record names, and a
head signature with its post-quantum half stripped off is refused. In every mode, an entry that drops or replaces the
post-quantum key its signing key had shown, with no record, is refused: someone holding only the Ed25519 key could sign
exactly that. A log whose post-quantum signing was turned off before 0.5.1 shows that mark, so its bundles now need
`--accept-unendorsed-rotation` (the in-app **Verify** names it instead). A one-item bundle carries every key-rotation record, so an item untouched since a rotation still
verifies. The log's own key-rotation records cannot be written through `POST /api/custody/log`. An export made after
the key changed, before anything new was logged, writes the record first, since the new key signs the export. A
verified bundle that crosses a rotation prints its line of keys, from the first to the last: compare any key you
already know with that line. With `--accept-unendorsed-rotation`, `--pin` proves nothing unless you already know the
last key, because a log cut and re-signed by someone else carries exactly such a record. The in-app **Verify** button
follows the key through the same records and names each rotation. On your own store it accepts an unendorsed one on its
word, and a key change with no record at all, which is what a log written before 0.5.1 shows when its key was
re-created then (the log cannot be given the record afterwards); an exported bundle with such a change is refused. Since 0.5.1,
changing only the post-quantum key writes a key-rotation record too, and every record names the whole previous key,
its post-quantum half included. Turning post-quantum signing on is followed without being asked. Turning it off is
endorsed by the old post-quantum key, which is still in the key folder, so it is followed too, when the post-quantum
library is installed (without it, the record is unendorsed). A re-created post-quantum
key cannot be endorsed and is refused unless you pass `--accept-unendorsed-rotation`, because someone who could forge the
Ed25519 key alone would write the same record. If post-quantum signing is on and this machine lacks the post-quantum
library, nothing is signed until it is installed or the setting is turned off; entries on ingest wait meanwhile. A
checker older than 0.5.1 refuses a log with such a record rather than misreading it.

```bash
python scripts/verify_custody.py custody_bundle.json [--pin] [--accept-unendorsed-rotation]
python scripts/verify_evidence.py bundle.json [signer_pubkey]
```

The custody checker exits 0 when verified, 3 for the older, weaker bundle format, and 4 when it verified only
because you passed `--accept-unendorsed-rotation`: its VERIFIED line then says the key change was unendorsed, never a
plain "verified", since accepting it proves nothing about who made that change.

**The exit code is the result.** Each offline checker (`verify_custody.py`, `verify_evidence.py`, `verify_claim_trail.py`) ends with a `RESULT` line built from its exit code alone; its own `VERIFIED` line says the same thing. Any other line that looks like a verdict is text quoted from the bundle, and if anything on the screen disagrees with `RESULT`, `RESULT` is the answer.

**A signed file that gives the same field twice is refused.** JSON allows it, but two programs can then read different content in the same file, so its signature cannot vouch for it. The offline checkers, the app's own checks, an annotation import and a restore refuse such a file and say why. No file this app writes does this.

The full design — and exactly what each mechanism does and does **not** prove — is
in [`docs/USER_MANUAL.md`](USER_MANUAL.md). *(A planned overhaul to make
this tab dummy-proof and largely automatic is captured in
[`docs/ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md).)*

### 3.8a Source integrity

*(The source-integrity desk moved into **Settings → Advanced → Safety → "Open the source-integrity
desk"**; coordination is also surfaced automatically now — as Home Leads, in the analysis
window's **Related** view, and as inline "N copies = one voice" badges on article lists
and the reader.)*

**What it's for:** seeing the *structure* behind your sources — and deciding, yourself,
whose signal counts. There is deliberately **no trust score**; a single number would
bake in bias and silence small, foreign, new or dissident sources. Full guide:
[`docs/USER_MANUAL.md`](USER_MANUAL.md).

- **Anti-amplification (propose → you dispose):** *Scan for coordination* finds
  near-duplicate floods published in lockstep across many sources, with their evidence
  (shared text, timing). By default they are only **annotated** — never silently
  collapsed. **Apply collapse** to count a network as **one voice** (in any count that
  measures consensus); it stays flagged, **Expand (revert)** restores the raw equal view
  exactly. Nothing is ever collapsed without your action. Echo-chamber Leads on Home
  carry the same action.
- **Source profile:** a panel of measured dimensions — coordination, novelty
  (originates vs echoes), output capacity, transparency facts, track record — each with
  its method and caveat, and **no composite score**.
- **Shared annotations (web of trust):** author descriptive, contestable facts about
  sources (ownership, leaning, coordination, corrections); **export** them as a
  **signed** bundle; **import** the bundles you choose to trust. *Who said what?* shows
  every attribution for a source and surfaces **dissent** — never averaged into a number.
  See [`docs/USER_MANUAL.md`](USER_MANUAL.md).

### 3.9 Settings

**What it's for:** preferences, the acquisition surfaces, and maintenance — organized
into **nine** sections via a sub-nav: **Graphics · General · Cards · AI · Wikipedia ·
OpenStreetMap · Agenda · Data & backup · Advanced**.
Open Settings from the **button at the bottom of the sidebar**; the command palette also
jumps straight here. Everything is stored locally; no telemetry.

Everyday use needs none of **Advanced**: collection plumbing, source management, keyword
curation, the statistics-producer directory, the calendar-feed catalogue, the diagnostics
desk, **Safety** and **Uninstall & wipe** all live there, in **folded sections that only
load their data once you open one** (the source catalogue alone can hold tens of thousands
of rows). Safety used to be its own subtab; it is now the second-to-last Advanced section,
with the two irreversible actions — **Panic wipe** and **Uninstall the app** — split out
into a section of their own (**Uninstall & wipe**) so neither can be reached by mistake
while you are reading about encryption. Nothing was lost in either move: every control
that was on the Safety subtab is still there, under the same headings. **Collect** and **Sources** are
documented above ([3.2](#32-collect-in-settings--advanced--collection),
[3.3](#33-sources-in-settings--advanced--sources)) and are reached through Advanced;
**Wikipedia** ([3.7](#37-wikipedia-in-settings--wikipedia)) keeps its own section.
Official **figures** are not here at all — they are data, so they live under
**Governments → Statistics**.

- **Graphics (Appearance):** themes, accent colour, density, **typeface**,
  and sidebar expanded/collapsed. (There is no text-size slider: it only ever scaled the
  root element, which almost nothing in the stylesheet inherited from, so it did nothing.
  Use your browser's own zoom — it scales everything, including the parts a root-only
  slider could never reach.) This section also holds the **Alternative interfaces**
  gallery (marked *Experimental*): eight opt-in skins — **Aurora, Atlas, Command, Field,
  Focus, Terminal, Canvas, Editorial** — over the same data and the same honesty
  guarantees; picking one reloads to apply it. (The former floating "Customize" drawer is
  now this first-class section.)
- **Cards (Leads on Home):** every Lead producer the app can run, grouped by its family
  (*Rising · Overtold · Undertold · Worth investigating · Check the framing · Keep watching ·
  Context · Data integrity*). Switch any one off and it stops appearing — that changes nothing
  about the articles themselves, only which prompts reach your Home. Where a Lead has
  thresholds they are now visible and adjustable, each with a stated **safe range**, a
  one-line note on what moving it does, and a **Reset**. You can always make a Lead
  *stricter*; the lower bounds exist so a Lead can never claim more than its evidence
  supports — the flooding check, for instance, will not go below the p<0.05 threshold,
  because under it the test can no longer tell a real surge from ordinary variation. Any
  value outside a range is corrected **and reported**, never adjusted in silence.
- **Preferences (General):** **Theme** (System/Dark/Light), **language**, and **Default
  search results**.
- **Keyword filtering (Advanced → Keywords):** "dumb" function words (the, you, not, …) are removed by a
  built-in multilingual stoplist. Tune it: set **minimum keyword length**, **drop
  purely numeric terms**, toggle the built-in stoplist, and maintain an **excluded
  keywords** list (one per line or comma-separated). Excluding hides a term
  everywhere but is reversible — stored mentions are kept. (You can also click ✕
  beside any keyword in Insights.)
- **Wikipedia offline baselines:** pick a **language edition** from a **flat list**
  (your UI languages first, then the largest editions), each option leading with the
  **native name** (autonym) — editions are language-based, not country-based, so there
  is no continent grouping. Each dump-eligible edition shows an **inline approximate
  size** (`~X GB`, from a bundled dated table — zero extra network) so you can judge
  before downloading; the exact size is read when the download starts. **Download** is
  resumable (pause/resume + a progress table). These offline dumps are heavy and
  optional, and are only for offline reading/search — live change-tracking (the
  Wikipedia tab) doesn't need them.
- **AI (local LLM):** a **Set up local AI** box at the top states the whole remaining
  plan in one place — which backend this machine will use (vLLM where a dedicated
  NVIDIA GPU can serve it, Ollama otherwise), what still needs installing, and the
  download sizes — and runs it from **one button** after **one** consent. It hides
  itself once there is nothing left to do; the per-component controls below it are
  unchanged, so you can still do each step yourself. Below that: the active backend
  and **why** it was chosen, installed models and a curated dated catalog, **pull** a
  model (a **queued** download job — one at a time, cancellable, with live byte
  progress; the bytes go over clearnet via the Ollama process, **not** Tor — stated at
  the consent prompt), **remove** one, and set the **active model**.
  **Hardware suitability** is stated once, here, with what it means for you: local
  inference is refused by default only below a floor (fewer than 4 CPU cores, or less
  than 6 GB of RAM, with no accelerator); running without a dedicated GPU, on a
  thin-VRAM card, or on a small unified-memory Mac is a **warning about what to
  expect**, not a refusal. It is **never a block** — a checkbox turns AI back on, and
  the disclosure stays visible either way. **Starting** the local AI is the top-bar
  **AI pill**, from any screen.
  A **"Behaviour & prompts"** editor exposes the four editable system prompts
  (summary / translate / synthesis / keyword extraction) and the model keep-alive.
  Those four prompts **ship in all twelve interface languages**, so a French or
  Japanese reader gets a summary written in their language rather than English work;
  the editor shows the built-in text for **your** language, and the exact prompt used
  is recorded with every result. Your own prompt, if you write one, is used **exactly
  as you wrote it**, in whatever language you wrote it. A **Custom extractors** list
  lets you define managed prompts that write AI-derived metadata (labelled
  *unreliable*, never the trusted keyword index).
  When Ollama isn't present, an **in-app installer** appears (Linux/Debian): it downloads
  the official install script, verifies it against GitHub's attested sha256 digest, shows
  a visible elevation step, and runs it — refusing on any digest mismatch. macOS/Windows
  get an honest pointer to ollama.com/download.
- **Statistics — the producer directory (Advanced → Official statistics):** a
  descriptive directory of government + international statistical producers. The
  **figures** themselves are data, so they live under **Governments → Statistics**,
  not in Settings. Every producer carries the **same descriptive stanced-source
  caveat** — an official figure states its producing agency and its stance — **never a
  per-source "controversial" label, verdict or score**. You can **add them to your sources** — a producer whose
  news/press section is known is enabled and collected from there, while one whose
  address has not been researched yet is added disabled rather than crawled into its
  dataset portal — and **fetch official figures** from documented machine endpoints
  (World Bank API / Eurostat SDMX), stored with their full provenance and a first-class
  **vintage** (a re-fetch is a new row, never an overwrite). Producers are shown **side by
  side, never averaged**, and a **Triangulate** view flags cells that mix incomparable
  units / seasonal adjustment / base years. **Check revision anomalies** flags, purely
  retrospectively, a stored figure whose newest vintage moved a past value unusually far
  for that series' own revision history (no score). The fetch egresses over your configured
  transport and is refused under airplane mode.
- **OpenStreetMap:** pick a map region (with a dated `~GB` estimate) and download
  it as a resumable, pausable task-manager job (gated by the one network-consent popup).
  **Downloading an extract does not add it to the app's map data.** The app cannot read a
  country for the first time yet; this is planned for a later version. Until a first country is
  read, the download can only give a rough preview on the world map. Today the first read is a
  manual developer step, not a supported feature: with the app stopped, from the app's folder
  and with its Python environment active,
  `python scripts/osm_ingest.py --extract PATH --country FR`
  (downloads are in the `osm_regions` folder of the app's data folder; an encrypted library also
  needs the passphrase in `OO_DB_PASSPHRASE`). On a first read the script does not check the
  passphrase: with a mistyped one it writes map data the app cannot open. In that case, delete
  `osm.db` in the app's data folder and run the command again; your library is untouched. If you
  chose another folder for your data, set `OO_DATA_DIR` to it for this command too. Once a
  country has been read, its places, roads and buildings can be shown on the map.
- **Newsletters:** import newsletters as articles — **anonymised at ingest** (the
  recipient is never stored, recipient echoes are redacted, known tracker parameters are
  stripped (per-recipient tokens can remain in a link) and server-side tracker wrappers are flagged; **nothing is ever fetched**, so importing
  can never reveal that you opened or clicked). Three paths:
  - **Choose .eml files** — a small multi-file upload.
  - **Import a whole folder** — point at a folder on this machine; every `.eml` under it
    imports as a **pausable, resumable background job** (visible in the task manager) that
    scales to 20 GB+ archives, skipping already-imported messages.
  - **Pull from a mailbox (IMAP/POP3)** — pull live from a mailbox, with a visible
    disclosure at the point of use (TLS to the provider, your IP is visible, **not** over
    Tor, credentials are not stored). Over TLS the server's certificate must match its name
    and come from an authority your computer trusts; otherwise the pull is refused before
    your password is sent, and the message says why. Through the API, a pull with
    `use_ssl` set to false (usually on port 143/110) first upgrades with STARTTLS under the
    same check, and is refused if the server does not offer it: your password is never
    sent unencrypted.
  - **Which publisher does each newsletter belong to?** — imported newsletters currently
    all sit in one bucket source. `GET /api/newsletters/publisher-preview` shows what a
    per-publisher filing WOULD look like for the newsletters you already have: each sending
    domain, how many messages came from it, and which existing source it resolves to (a real
    eTLD+1 from a bundled Public Suffix List — so `email.bbc.com` resolves to `bbc.com` — with
    newsletter platforms handled the other way round, so two Substack publications never
    collapse into one "Substack"). It is a **preview only**: nothing is attached or moved, and
    where the evidence does not decide, it says so instead of guessing.
  - **Remove imported newsletters** — delete every imported-newsletter article (.eml +
    mailbox) from the live corpus, for replacing a faulty set with a clean re-import
    (restore is additive, so leaving newsletters out of a backup never removes them — this
    does).
- **PDF documents:** **Import documents (PDF)** brings your own PDF files into your corpus, as their own source
  ("Imported PDFs"). Pick files and press **Import PDFs**, or give a folder on this machine and press
  **Import folder**. Nothing is fetched: each file is read on this machine. Importing the same document again is
  skipped.
  - **Each PDF is read in a separate process with limits.** The app reads a PDF's text in a separate program that
    holds no key, no setting and no network, and may start no other program. It is stopped after about two
    minutes. Its memory is capped at 1 GB on Linux, and on Windows when the system allows the cap; on macOS
    memory is not capped, and the time, page and text limits still apply. At most
    two PDFs are read at once; others wait their turn.
  - **A PDF whose reading fails on any page is refused whole.** If a limit stops the reading, or if any page cannot be read, the
    whole file is refused and nothing from it is stored. The result says how many files were
    "refused by a safety limit, not imported" and how many were "with pages that could not be read, not imported",
    and gives the reason for each of the first eight files skipped, for example
    "Refused by a safety limit: time", "Refused by a safety limit: memory", "Refused by a safety limit: text size",
    "Refused by a safety limit: page count", "Refused by a safety limit: PDF structure",
    "Refused by a safety limit: a reader limit on a page", "{n} of {m} pages could not be read; not stored", or
    "The PDF reader stopped unexpectedly (code {code}); not stored". Such a file is not sent to OCR either.
  - **Scanned PDFs.** A PDF with no text layer is read by OCR only when the optional `[ocr]` extra and the Tesseract
    program are installed; the result is marked as read from a scan. OCR runs in the app's own process and
    in Tesseract, outside the limits above. It reads the first 50 pages at most and skips a page it cannot read, and
    the result does not say so.
  - **Pages that are only an image.** In a PDF that has text, a page that is only an image counts as read: its
    content is missing from the stored text, and the result does not say so.
  - **Copies stored by earlier versions are not re-checked.** Before 0.7, a PDF with some unreadable pages could be
    imported with those pages missing, without a word. Such copies stay as they are.
- **Data & backup — the unified Export / Import:** one place to back up your library, at
  **any database size**. **Export / Back up…** opens a dialog: pick a **destination folder
  or drive**, tick what to include (corpus, imported newsletters, local LLM models,
  offline maps, Wikipedia dumps), and give a **passphrase** — the encrypted corpus streams
  into that folder as **independently-authenticated volumes plus Reed-Solomon parity** (so
  a lost/corrupt volume, even a corpus volume, can be rebuilt), and the large public blobs
  (models / maps / dumps) are copied **as-is**. There is **no size cap** and the archive is
  never held whole in RAM. The passphrase has **no recovery** — a lost passphrase means the
  corpus backup can't be opened.
  - **What a backup does not hold.** Eight things are in no backup and stay in the app's data folder: bulletin
    editions (`bulletin/editions`), import reports (`import_reports`), keyword rings loaded or changed on this
    computer (`rings/keyword_rings_local.yml`), excluded keywords (`keyword_filter.json`), the newsletter draft
    (`briefing_draft.json`), dismissed cards with the reasons given (`briefing_dismissed.json`,
    `briefing_dismiss_reasons.json`), the local anchor book of the custody log (`anchors.db`), and custody
    entries still waiting to be written to the log (`custody_pending.jsonl`, `custody_pending.unreadable`). An
    uninstall that wipes your data erases them. To keep them, close the app and copy them yourself; the copies
    are not encrypted (only the anchor book may be). On a new install that has none of its own yet, put them at
    the same places in its data folder while the app is closed, except the waiting custody entries: they belong
    to the library they were made for. An encrypted anchor book opens only where the passphrase is the same. A
    copy of the whole data folder, made with the app closed, holds them all.
  - **Each export makes its own dated folder.** The destination you pick is the PARENT:
    inside it, every export creates `YYYYMMDDHHMM_OpenOmniscience_Backup` — the local date
    and time the export started, so the folders sort in the order you made them. A second
    export in the same minute gets `_2`, `_3` and so on. An existing folder is **never
    written into**, so an earlier backup on the same drive cannot be damaged by a later one.
  - **Every export is a full new backup.** Nothing is reused from an earlier one, so an
    export costs the time and the space of everything you selected — and in exchange every
    byte in that folder was written by that one pass.
  - **Re-read every volume after writing and check it (verify)** (on by default). When the last volume lands, every volume is
    read back off the destination and its checksum compared with the one recorded when it
    was written. It reads every byte a second time, which roughly doubles how long an
    export takes on a slow drive. The re-read goes past this computer's own cache where that
    can be done and checked (Linux and macOS flush each volume, drop its cached pages and
    then check that none is left in memory; Windows reads with its file cache bypassed), so
    it catches a drive that accepted the write and stored something else; the completion
    panel then reads **"Verified"**. No re-read reaches past the drive's own internal cache.
    Where it cannot be done or checked (a network share; a disk image or file container;
    ZFS, btrfs, tmpfs, FUSE or another file system whose cache cannot be checked; on
    Windows, a volume whose sector size is over 4 KiB, or a compressed, encrypted (EFS),
    sparse or deduplicated file),
    the re-read can only show the bytes this computer sent: the
    panel then reads **"Written and re-read"**, never "Verified" (parity and the checksums a
    restore reads still check the drive). If it reads neither, it says which of the four
    reasons applies: verification was turned off, it was cancelled, the set could not be
    re-read, or it **failed** and names the volumes.
  - **`BACKUP_SUMMARY.md`** is written beside `volumes.json` at the end of every export:
    the same facts the completion panel shows — volumes, bytes, rows per table with
    articles first, files copied per category, elapsed, destination, encryption state,
    schema and app versions, the verify result, and the attribution lines that apply to
    what the backup holds. It is there so the folder explains itself on a removable drive
    years later, when the panel that stated all this is long gone. It is a description,
    not a signature: `volumes.json` carries the per-volume checksums that prove the bytes.
    **It is also the one file in that folder that is not encrypted** — the corpus is
    unreadable without your passphrase, and this summary is plain text beside it, saying
    how many articles, sources and tracked documents the corpus holds. That is the trade
    the file makes, it is stated in the file itself, and you can delete it if the folder
    explaining itself matters less to you than saying nothing to whoever finds the drive.
  - **Exports are never scheduled.** There is no automatic or timed export and none is
    planned — an export is a **deliberate act**, because it writes your corpus somewhere
    you chose, at a moment you chose.
  **Import…** points at a folder, finds what's importable inside it (a backup to restore,
  large data, or newsletters), and restores it. **Restore is additive-only** — it
  **complements** your corpus and **never replaces** it: nothing you already have is
  overwritten, duplicates are detected bit-for-bit, and a conflicting value **keeps your
  local one and reports both**, never averaged.
  - **Links in a backup are never followed.** A folder in the backup that is a link (on Windows also a junction or mount point) is not restored, and the import says so: the checklist shows it as "a link, not restored" and the result reads "Restore incomplete". To restore it, copy the real folder into the backup in place of the link. A restore also never writes through a link in your own data folders. A OneDrive placeholder is not a link and restores normally. Stated limits: a *hard* link inside a backup is not detected (it can only point at a file on the same disk); on Linux and macOS each file is opened folder by folder without following a link, so a folder swapped for a link at the last moment is refused when the file is opened; on Windows the moment between checking a file and opening it is narrowed but not closed, so any program running on the computer could still swap a file in that moment. **A file the app cannot read does not stop the restore:** it is left out, the rest is restored, and the result reads "Restore incomplete: N files not restored" with the reason for each (permission denied, no longer there, not a file, could not be read, or a folder that could not be listed). Nothing half-copied is left behind, and running the import again brings back only those files. **Files the backup's current manifest does not list are restored too, and counted apart.** A backup pass adds files and never deletes them, so a file you deleted from your data folders, a model included, can still be on the backup drive and comes back on restore. The checklist row shows "(N not in the manifest)" and the result counts such files per kind as "Restored, but not listed in this backup's current manifest; they may come from an earlier or interrupted backup pass". The manifest is signed with a key it carries itself, so anyone who can write to the backup folder can rewrite it: at most it can reveal accidental damage, and only Verify checks it. It never shows where a file came from, and a count of zero does not mean the files are genuine. **Hugging Face models are restored into the Hugging Face cache folder of this computer:** the folder HF_HUB_CACHE names, whatever it is called, or "hub" inside HF_HOME. Before you choose, the checklist shows it as "Hugging Face models are restored to: …". If that folder cannot be used here (it cannot be written to, its path is taken by something that is not a folder, or it could not be worked out), the checklist says so, those models are left out, and the result reads "Restore incomplete — the Hugging Face model cache was not restored". A model file already there is kept, never replaced. Before this version, a cache folder not named "hub" was not backed up; the checklist says so for a backup made then. They are restored only when you tick “Also restore the Hugging Face models this backup carries”, which is never ticked for you; this holds for a folder backup and for an encrypted backup that carries them. **A backup never writes through a link either.** If a category folder inside the backup folder (for example `wiki_dumps`) is a link, the large-data copy stops before copying anything, and the message names the folder and where the link points. Replace the link with a real folder, or choose a backup folder on that other drive. Before this version, the copy wrote through such a link. **Verify does not read through a link either.** A file reached through a link (its category folder, a folder below it, or the file itself), a link the manifest does not list, or a folder on another drive inside the backup is listed as a link, not checked, and Verify does not report the backup as sound. Before this version, Verify read through a linked category folder and could report OK on a backup that a restore leaves incomplete.
  - **Import reports.** Both a restore-merge and a folder newsletter import
    automatically write a **persisted report** to disk afterwards (in the ARTICLES
    unit — never a cross-table row-sum that reads like millions of articles when it
    is really rows across many tables) — how many articles came in, how many were
    screened out as non-articles (see **Non-article screening**, below), and the
    "work induced" it leaves behind (e.g. how many newly-imported sources are still
    awaiting qualification, see [§3.3](#33-sources-in-settings--advanced--sources)). The report itself stays in the data folder of this computer (`import_reports`); a backup does not hold it. It is
    downloadable via `GET /api/backup/import-reports` (list) and
    `GET /api/backup/import-reports/{filename}` (as JSON, or `?format=md` for a
    readable Markdown rendering) — or read them in **Settings → Data & backup → Import history**, newest first,
    each with an **open report** link.
  - **Backups an import left out.** When an import holds several backups and the passphrase given does not open
    one of them (or a backup's first volume does not open and its list of volumes could not be checked), that
    backup is left out: nothing from it is imported, the other backups do not wait for it, and the large data in
    its folder and the Hugging Face models it carries are left out with it. While the import runs, the task
    manager shows how many were left out (**Left out**: N). Afterwards they stay named:
    **Settings → Data & backup → Import history** lists them as their own entry, with the reason, what was left
    out with each, and an **open report** link to a short report; the **Last import** line in the **Import**
    window counts them. That report, like every other import report, stays in the data folder; a backup does not hold it. The Diagnostics and
    Field data files count left-out backups but never name them. To bring one in, import it again with the right
    passphrase; if its list of volumes could not be checked, the backup itself may have changed, and the passphrase
    may not be enough. If no backup would be left to import, nothing starts and the message says why.
  - **Non-article screening.** Every restore-merge and folder newsletter import
    automatically screens the articles it just brought in and **quarantines** — kept,
    never deleted, and reversible — any that match the same extraction-validity
    criteria the source qualification trial uses (a nav-menu page, a link list, a
    broken scrape). A quarantined article is excluded from search and analytics but
    stays in the database and rides your backups; the tally is in the import report.
    Since 0.5.1 "analytics" includes every keyword figure (the counts, the windows, the
    trends, whichever store answers them), the per-language series in the Library and the
    language-balance setting that paces collection: before, those still counted it. The
    faster stores behind the keyword charts catch up after their next background rebuild,
    and until then the app answers from the live tables, which already leave it out. A
    selection brushed on a trend chart says how many quarantined articles it left out.
  > **Legacy / migration paths (kept for older backups).** A separate panel restores an
  > **older single-file `oo-backup-2`** archive with the same additive-merge **preview**
  > (new / duplicate / conflict) before **Apply** (on a verified staged copy, atomic swap,
  > a `pre-restore-*.db` snapshot kept beside the database). A raw **Download backup (.db)**
  > snapshot (SQLite online-backup API) is tucked under *"Older backup tool…"* for manual
  > use. **The destructive "replace your corpus" restore was removed entirely** — no flow
  > can overwrite your data, and restoring an **encrypted** backup never silently decrypts
  > your corpus.
- **Maintenance (Diagnostics panel):** **Clean up keywords (re-index, then prune)** and
  **Re-index the whole corpus** run a **pausable background job with a persisted cursor**
  (it survives a tab close or restart and resumes where it stopped). Run the cleanup after
  a keyword-engine upgrade to apply the newer stoplists/families to existing articles.
  **Fold keyword forms (studies → study)**, beside it, does the one part of that cleanup
  lemmatisation needs without re-reading any article: keywords indexed before lemmatisation
  was added keep "studies" apart from the "study" new articles use, and the fold files those
  older mentions under the base form exactly as a re-index would. It then sets each
  keyword's language from the languages of its mentions. Phrases, names and keywords your
  families or groups use are never folded. It is a pausable job in the task manager, and
  **Fold report (.json)** shows what the last completed fold counted and its largest folds.
  A fold cannot be undone; a later prune removes the keywords it emptied.
  **Re-index search (Arabic, Chinese, Japanese)** indexes articles written before this
  version the way new ones are, so older Arabic, Chinese and Japanese articles are found by
  word too. It reads each article once and re-indexes only those whose search entry would
  change; it is a pausable job in the task manager, and **Search re-index report (.json)**
  shows how many it checked and re-indexed, by script. Run it again after upgrading jieba or
  the Japanese dictionary: the articles the new dictionary splits differently are
  re-indexed, and the report names the versions it ran with.
- **Temporary field-test instrumentation (0.0.8 live-test cycle).** During this
  cycle the app automatically exercises each network surface once *inside your
  own collect passes* (calendar-feed verification in polite batches, the market
  and index feed imports, one law track, one wiki track) and records every
  outcome verbatim in `data/field_test.jsonl`, included in the debug bundle.
  **Purpose:** recurring self-improvement of the default install's source,
  feed and calendar lists from real verdicts — the maintainer reinstalls,
  clicks through, and shares the bundle with development. **It is off by
  default since 0.1** — enable it for a live-test cycle with `OO_FIELD_TEST=1`.
  Nothing is ever transmitted by the app: logs stay on this machine until *you*
  download and share them. Boot remains fully offline either way.
- **Diagnostics log:** a shareable synthesis of how the app sees your corpus — generated
  only when you click, counts and structures only (never scores), and only you decide who
  gets the file. The panel has ONE **Diagnostics** button, its **Thorough** box, and two small links, **All keywords** and **Save the last Diagnostics again**; every other log in this table is a **member of the Diagnostics archive**, not a button of its
  own (several hold more than one report: `selftests.json` carries the thirteen mechanism self-tests
  with a verdict each, `storage.json` the footprint, composition, volume and persistence reads,
  `contention.json` the write gate and the stall attribution, `ai-runs.json` the last AI-job results,
  `run-journal.json` the summary and its lines, with backup labels and folder paths taken out; a merged member's `merged.replaces` in the manifest
  names the files it replaced, so an old archive can be read against a new one):

  | Export or archive member | What it is |
  |---|---|
  | **Diagnostics** (and its **Thorough** box) | ONE archive with everything this install can say about itself, built in the background (the app stays usable) and then handed over: **one file** when it fits in 200 KB, otherwise **numbered files of at most 200 KB each** (`…-part-03-of-12.zip`) plus a small `…-manifest.zip` that lists every file with its size and SHA-256. Each file opens on its own in any unzip tool. **Quick** (the default) writes the records first, with collection still running, then as many scans of your corpus as fit in ten minutes, shortest first; a scan that did not fit is **named in the file** as not run, with why, never dropped silently. **Thorough** (the box beside the button, empty again each time the panel opens) runs every scan, each up to five minutes, with collection paused while they run (27 to 47 minutes measured on a large corpus). It has no total limit unless you set one in the field beside it (this run) or `OO_DIAG_THOROUGH_BUDGET_S`, in seconds (the whole install); a scan a limit stops reads "not finished, budget reached" in the file, never a pass or a fail, and `manifest.json` opens with `scan_limits`: the limits that run used and where each one is changed. The file's `manifest.json` says which mode ran, the machine it ran on (build, library versions, memory tier, the names of the `OO_*` switches that were set, never their values), and for each member its area (memory, storage, database, sessions, runs, keywords, interface, sources, AI, self-tests, build). See "Saving the numbered files" below |
  | **Save the last Diagnostics again** (a link under the button, shown once a build exists) | the same finished archive, saved again (type a part number in "Start at part number" first and it starts there, so you can resend only the ones that failed to upload). It only reuses an archive you have already built — it never starts a new build. If a single log is too large to fit one file it is cut on record boundaries into numbered pieces, and the manifest says which (a byte cut, `.part0001of0003`, is the last resort and is named in `volumes.json`) |
  | **All keywords** (a link) | the per-keyword list: every keyword in the corpus (not just the top per language), with no total size cap, as numbered files of at most 200 KB each. The first files hold every language's top 5,000, so if you cannot send them all, send them in number order. It is written to disk a batch at a time, so the app's memory stays flat whatever the corpus size; a big corpus makes many files (the page says how many before you save any) and takes minutes, and the export stops with a clear message (and removes its partial files, where the drive lets it) if memory or disk runs short. Everything else the keyword log held is, where the Diagnostics build ran it, in the Diagnostics archive as `keyword-log-digest.json`: the families (the top 1,000 printed, every family counted in the file's summary), your corrections, the super-groups, the per-source concentration, the stop-word and ring candidates and the corpus counts, as the keyword log held them, plus the top 100 keywords by mentions with the number left out. A Quick build on a large corpus can name the digest as not run because it did not fit the ten minutes (tick **Thorough**), a computer without the memory for it names it as declined, and a digest that runs past its own five-minute limit is named as skipped (Thorough keeps that limit); this link is then the way to the keywords, and its own summary is built over every keyword, not only the first 5,000 of each language. On a computer short of memory that still runs the digest, the families are grouped over the first keywords of each language only, and the file says so and points to this link. There is no button to save the last set of keyword files again: after you reload the page, press the link to build a new set |
  | **Keyword self-test (.json)** | a golden-case check that keyword pre-selection still behaves (e.g. *WHO* ≠ *who*) |
  | **Keyword-engine report (.json)** | composition, entity precision, translation/tag coverage, per-language status |
  | **Keyword-growth curve / (.json)** | cumulative distinct keywords vs words added (is the vocabulary saturating?) |
  | **Home-card diagnostics (.json)** | does each Home Lead open its exact corpus or a fuzzy fallback? |
  | **Date-extraction log (.json)** | date-tagging coverage |
  | **Month occupancy (.json)** | of the month names the keyword filter drops, how many were actually part of a date — the evidence for whether that filter should become date-aware |
  | **Keyword fan-out (.json)** | how many keyword rows share one normalized term: the number of terms and of rows, then the 50th, 90th and 99th percentile and the largest number of rows one term owns, plain and with each term weighted by its mentions. Counts only, never a term; not read while an import runs; the **Field data** button saves it too |
  | **Network log (.json)** | fetch outcomes with transport-aware verdicts |
  | **Performance report / Scaling benchmark / Rollup benchmark (.json)** | timings and scaling checks |
  | **Debug bundle (.json)** | a consolidated support bundle |

  **Saving the numbered files.** The page says how many files are ready ("13 files of at most 0.2 MB each are ready (manifest: 1, numbered parts: 12)"; each file name says its place, `…-part-03-of-12.zip`)
  and hands them to your browser **five to a click**, the manifest first, because five is what one upload message takes and a click is what makes a
  browser accept a download. Your browser may ask once to allow several downloads: allow them. After the first five the button says "Save the next 5";
  "Save all the rest" is offered whenever more than five files remain, for one click that does everything. A bundle of five files or fewer, which is the usual case, is
  handed to your browser by the page itself when the build ends (the click that started it is long past); "Save the last Diagnostics again" sends the same files again. The page can only *ask your browser* to save
  a file, so it says "Asked your browser to save 5 of 13 files", never that they are saved: look in your downloads folder (a browser that refused the
  several-downloads question saves nothing and does not tell the page). While files are on their way the buttons are greyed, and a second click does
  nothing. Every Diagnostics file is at most 200,000 bytes, every keyword-list file at most 200,000 too (the size this app splits at; `OO_DIAG_VOLUME_MAX_MB` changes the Diagnostics one only) and opens on its own, so you can send some now and
  the rest later. To send again only some files, type a part number in "Start at part number" and press "Save from this part": it hands over five files
  from that part (the manifest is not saved again), and a number past the last part starts at the last one and says so. A number you type in the same box also tells
  "Save the last Diagnostics again" where to start (a number the page wrote there itself is ignored, so "again" with the box untouched
  starts at the manifest). Sending a part again does not move "Save the next 5": it goes on from the furthest file already handed to the browser. Typing a number ahead of the files already saved skips the ones in
  between (the count in the status line says how many were asked for); type the first missing part number to fill the gap.
  A set is complete when every name from `…-part-01-of-NN` to `…-part-NN-of-NN` is present and its SHA-256 matches the
  manifest. To read a set with the analysis script, give it the folder (or any one file of it): `python scripts/analyze_keyword_log.py <folder>` — it
  names the parts that are missing or differ from the manifest, skips a part that is damaged, and reads the rest.

  The same panel also runs local **source enrichment** (deduce topic tags from your
  corpus) and consented **Wikidata** passes (source types, new-source discovery).
- **Safety & at-risk use (Advanced → Safety):** tools for journalists working under
  pressure, each labelled with its **honest limit**:
  - **At-rest encryption (default for new corpora).** New databases are
    SQLCipher-4-encrypted on disk: at every start the app asks for **THE
    passphrase** — one stable secret, like a user ID (`OO_DB_PASSPHRASE` for
    scripted/headless runs). **There is no recovery and no decryption
    alternative**: a lost passphrase costs re-collection time, because the
    corpus is rebuilt from the web — it holds nothing personal beyond what was
    scraped and deduced from public sources. Existing plaintext corpora keep
    working untouched; **Settings → Advanced → Safety → "Encrypt this corpus…"** converts
    one *in place* (explicit consent, full verification before the swap, and a
    deliberate plaintext snapshot kept as your escape hatch — the same panel lists it
    with the other unencrypted files the app finds, each with an Erase button where that is safe; a file to
    keep says why). Encrypting does not securely erase the
    disk: the earlier plaintext file is overwritten once and then deleted where
    the file system allows it (one that cannot make a second link, such as FAT,
    leaves it deleted only), but
    SSDs and copy-on-write file systems may keep its old blocks, and the app's
    temporary files (including the analytics offload folders) are deleted, not
    overwritten, so their contents may stay recoverable from the disk until it
    is reused, and so may the snapshot's after you delete it. Full-disk encryption that was on when
    they were written protects them; overwriting free space (the app
    offers it after a panic wipe) may help, but not reliably on SSDs or copy-on-write file
    systems. Encrypt
    from this panel rather than `scripts/encrypt_db.py` while the app runs. The **doctor** (`GET /api/system/doctor`,
    and the same panel) attests the *real* state of every store by reading the
    file headers — corpus, custody log, signing keys — never by assumption.
    "Encrypt" covers several stores under one passphrase, the library first. If
    a later store cannot be encrypted (a file another program holds, a full
    disk), the library stays encrypted and open with that passphrase, the panel
    says which stores are still unencrypted, and they are finished at the next
    unlock or when you press the encrypt button again with the same passphrase.
    The panel never says every store is encrypted while one is not, and it names
    any plaintext pre-encrypt copy still on the disk. It also opens each other
    store with the passphrase the app holds: a store encrypted under another
    passphrase (or damaged) is shown as such, named, and left as it is; a store
    another program has open right now is shown as in use (try again in a
    moment), never as unencrypted; a store not checked yet is named in a line of
    its own; and a store that cannot be read says why (permission refused, too
    short to be a database, a read error). A save that was already under way on a
    store when it was encrypted is refused rather than written to the replaced
    file; do it again.
    **The honest limit:** at-rest encryption protects a *seized or copied
    file*. It cannot protect a compromised running session (the key lives in
    memory while the app runs), and it is independent of full-disk encryption
    only if the two passphrases differ. Plaintext operation remains available
    as an explicit choice (`OO_DB_PLAINTEXT=1`) — the app never shows a lock
    screen over a plaintext file, because that would be fabricated security.
    Backups from an encrypted corpus work unchanged: artifact members are
    portable, the encrypted artifact's own envelope protects them at rest,
    and restores preserve your corpus's encryption (verified by tests).
  - **Encrypted backup** — a passphrase-protected snapshot (AES-256-GCM + scrypt).
    A lost or wrong passphrase means the file cannot be opened: there is no recovery.
    To bring an encrypted backup back, use the **additive merge restore** in
    **Data & backup** (above) — it previews, then complements your corpus without ever
    replacing it, and never silently decrypts your live store. *(The old destructive
    encrypted-replace restore was removed.)*
  - **Database maintenance** — *Compact database (VACUUM)* rebuilds the database
    file: it reclaims the space deletions leave behind (shown as “Reclaimable
    space”, a real `PRAGMA freelist_count` reading) and defragments the indexes.
    It takes time proportional to the file size and pauses collection writes
    while it runs; the result reports the real bytes freed and duration. It
    never interprets or removes data. It builds the compacted copy in memory
    (writing it to a temporary file corrupts an encrypted file at the app's page
    size, measured), so it first checks that the computer has the memory for it
    (about 1.25 times the part of the file that is in use, on top of the free
    memory the app always keeps for itself) and room on the drive (about twice
    the part in use, plus the size of the file's log), and when either is short
    it says which, with the numbers, and does not start. A figure it could not
    read is not checked, and it says that too.
  - **Network fetch mode** — *Transparent* (default; polite, names the tool in the
    User-Agent) or *Protected* (the app's web fetches routed through a proxy **you** run,
    e.g. Tor, with a generic User-Agent). The one User-Agent exception is the app's API
    and dump requests to Wikimedia's servers (its Wikipedia, Wikidata and dump features):
    Wikimedia's API policy asks each tool to name itself, so in protected mode those
    requests still carry the tool's own User-Agent, through the same proxy and only over
    https. Anything else fetched from a Wikimedia site (an article collected like any other
    page) gets the generic one. Two things connect directly even in protected mode, as
    the network consent window's hover says for each: the newsletter mailbox pull and
    OpenTimestamps anchoring. The local-AI downloads do not go through the proxy either,
    so the app refuses to start them while protected mode is on.
    Protected mode **cannot guarantee anonymity** — you must run and trust the proxy
    yourself; it refuses to enable without a proxy URL. SOCKS proxies such as Tor need
    nothing extra installed. In protected mode the proxy looks up the name of every site
    reached through it, never the app itself: `socks5://` is used as `socks5h://`, and
    `socks4://` as `socks4a://`. In transparent mode the proxy is not used, and this computer
    looks names up itself.
  The two **irreversible** actions live one section further down, under **Advanced →
  Uninstall & wipe**, deliberately away from everything above:

  - **Panic wipe** — irreversibly deletes the corpus and keys on this machine, the app's log
    files (in a git checkout, every file at the top of its own `audit/` folder; elsewhere,
    such as a folder set with `OO_AUDIT_DIR` or a packaged install, only the files with the
    app's log names; a subfolder is left and named), and what this
    page kept in the browser's storage (your search tabs, among others) (double-confirmed).
    **Your browser's own history and cache are outside the app's reach:** its history keeps
    the addresses of the pages you opened, searches included, and versions up to 0.6.0 also
    let its cache keep the articles you read. Clear them in the browser itself (*Clear
    browsing data*: browsing history and cached files). **What it leaves:** without the passphrase, an erased
    encrypted library cannot be read. Someone who has both the disk and the passphrase may still read it
    from freed disk space, so the app then offers to overwrite the free space of the disk: choose **Triple pass**, since one pass was not enough
    in our tests. It can take a long time on a large disk, and the result says whether it ran. Close every tab and window of the app when you are done: they may still hold in memory what they showed. The `panic` command line does not offer this overwrite. **Limit:** an overwrite does *not* reach everything on an SSD, flash or
    copy-on-write disk; full-disk encryption (LUKS/Qubes/Tails) that was on from the start is the protection there. There is also a `panic` CLI and an `--ephemeral` run mode
    (RAM-only data, wiped on exit).
    **The erase is complete only when no other program has the database open.** A program that still has it open (a second copy of the app, a database tool) can write the database's key material back to the disk while the erase runs. On Linux and macOS the erase looks for one, keeps overwriting for up to two seconds while it is there, and if it is still there at the end the result says the erase may be incomplete. A program that has the database open but holds no lock on it at that moment cannot be seen, so the check can miss it. On Windows, and wherever that check fails, the erase cannot tell, and the result says so.
  - **Uninstall the app** — removes the app's **virtualenv** and **desktop launchers**,
    then stops the server (type-confirmed). In the default **Minimal** mode your **data is kept** (use Panic wipe first to
    destroy it) and the app folder is left in place to delete manually. Similar to
    `./install.sh --uninstall` or the **“Uninstall Open Omniscience”** desktop icon the
    installer creates next to the two app launchers. Those (and `install.ps1 -Uninstall` on Windows) name the folder your data is in
    first, and offer to delete it only when nothing in it looks like yours by its name (a file you put inside one of the app's own folders, such as `annotations`, would go with it).
    The modes that delete the app folder delete it only when it is the app's own install folder: it holds the
    app's `install.sh`, its code and a `pyproject.toml` naming `open-omniscience`. Even then it is kept when any of
    these is true: it is, or sits inside, a Python packages folder; it holds an installed package's `.dist-info` at
    its top; it holds a Python packages folder or another Python environment; it sits inside the installation folder
    of the Python running the app; it is, or holds, your home folder or a drive's root. The app's own `.venv`, and
    the Python its installer put in the folder for it, do not count in these checks. Neither does an environment
    inside your data folder or columnar store: it stays or goes as that folder does.
    Files of yours in the app folder are deleted with it: move them out first.
    The preview and the result say why a folder is kept (while the app is locked there is no preview: the result says
    it).
    The app's own virtualenv is deleted in every mode, also when the app folder is kept, except when that folder does
    not hold the app's own files; is, or sits inside, a Python packages folder; holds an installed package's
    `.dist-info` at its top; holds the packages folder of the Python running the app (its own `.venv` and its
    installer's Python aside); or is, or holds, your home folder or a drive's root.
    If your library or data folder is inside that `.venv` and is not being erased, the whole `.venv` is kept and you
    are told why; `install.sh --uninstall` and `install.ps1 -Uninstall` do the same.
    A `.venv` that is a link goes only with the app folder, as a link. The virtualenv it points to is never removed
    through it; when that virtualenv is inside the app folder, and not in your data folder or columnar store, the app
    folder and the link are both kept.
    If your data folder or columnar store is inside the app folder and stays, even after a wipe, the rest of the app folder is
    deleted around it; on Windows the whole app folder is then kept, except the virtualenv. If you
    installed the app with pip from a wheel or source archive on the Releases page, remove it with
    `pip uninstall open-omniscience` (0.7, row 1288; earlier releases deleted the whole packages
    folder there).
    The uninstall never crosses into another disk: anything inside a folder it removes that is on another disk or file system,
    a mount point, or on Windows a junction or volume mount point, is kept untouched, and the preview and the uninstall log name it (0.7, row 1289).
    The installers' own uninstall (`./install.sh --uninstall`, the **“Uninstall Open Omniscience”** icon and
    `install.ps1 -Uninstall`) never deletes the app folder. After one question it removes the virtualenv and the
    launchers. The Python that `install.ps1` downloaded for your account stays, and the script names it, because
    another copy of the app may use it. It offers to delete the data folder only in the case described above, and
    that takes two more answers, both yes (`install.ps1 -Yes` never gives them). Everything in that folder is then
    deleted, and nothing is overwritten first. The script never deletes any other data folder, nor a columnar store
    kept outside it: to wipe that data, use the app's own uninstall in Secure mode instead. If the script cannot
    tell where your data is, or its drive is not connected, it deletes no data.
    Anything inside the folders it removes that is on another disk, a mount point, on Windows a junction or volume
    mount point, or whose identity cannot be read, is kept, with the folders holding it. A link is removed as a link,
    never followed; a data folder that is itself a link is kept, with what it points to. At the end the script lists
    what it kept and why (0.7, row 1305).
    On macOS neither the app nor the script recognises a mount of the same disk.
    The app's data in your data folder and columnar store is wiped in Secure mode, and in Customize when you tick
    **Also wipe my data and keys**, wherever they are, even on another disk, since you chose those places. If the data
    folder is the default one, is named `OOS data`, or holds nothing but files and folders with the
    app's names (`cache`, `keys`, `leases`, `models` and `runtime` do not count as such), everything in it is wiped,
    files of yours included, except items the app does not recognise inside a few of its own folders (such as `keys` and `models`), which are left and counted. Any other
    folder that also holds files the app did not write, and in every case a drive's root, a mount point, your home
    folder, a folder above it or one of its standard folders (such as Documents), and a folder the app cannot list, loses only the files
    and folders that carry the app's names (some of these folders, for example `diagnostics`, go with all they hold). In a columnar store
    kept outside the data folder, only the app's own files are wiped.
    A default data folder that is a link to a folder elsewhere is the exception: it too loses only the files and
    folders that carry the app's names. If this install has a second data folder with a library in it, an erase
    inside the app reaches only the folder in use, with everything of the app inside it. To erase both, quit the
    app, open a terminal in the app's folder and run `.venv/bin/open-omniscience panic --both` (on Windows,
    `.venv\Scripts\open-omniscience panic --both`). It starts at once, without asking you to confirm, and cannot be
    undone; without `--both`, it asks which folder to erase.
    On Windows a OneDrive placeholder, a deduplicated or a compressed file counts as an ordinary file: a Secure overwrite of a
    cloud-synced file may reach only the local copy, and copies already synced to the cloud are not touched.
    If you choose a mode that also wipes your data, that erase runs after the app has stopped and records what it did in `.open-omniscience-uninstall.log` in your home folder. It too is complete only when no other program has the database open: the log says when another program still had it open, or when the erase could not check (it never can on Windows). A program that has the database open but holds no lock on it at that moment cannot be seen, so the check can miss it.

  **Both also work while the app is locked, without the passphrase** (0.7, R1032): the
  unlock screen shows **Wipe without unlocking**, with the panic wipe and the uninstall and
  the same confirmations as inside the app. This is deliberate: a panic wipe is for the
  moment you cannot or must not unlock, and the files can be deleted by anyone at the
  computer anyway. Anyone who can use this computer's browser while the app is running can
  therefore wipe it. The server accepts these two actions, and declining the legal documents,
  only from the app's own page (the page's own address and a code the app makes fresh at
  each start); a program that sends neither is refused. Run while locked, the erase cannot
  use the key, so it calls the database encrypted only from evidence it can read without
  the key, and otherwise says it could not be confirmed as encrypted and overwrites it as a file that may
  be unencrypted; the unlock screen shows the erase's own summary, not the full result panel, and
  offers the same overwrite of the free disk space after a panic wipe.

  Governance and the dual-use red lines that bound all of this are in
  [`GOVERNANCE.md`](GOVERNANCE.md) (also in **Help & docs**).

**Import: keeping analysis made by another version.** For a backup analysed by another
version of the app (another Python, Unicode or word-splitting library), the import dialog
offers *Keep analysis from another version where a sample matches*, unticked by default.
Without it, those articles are analysed again here, which is most of an import's time.
With it, up to 300 random articles per language are analysed again and compared; where
every one matches, that language's analysis is kept and each such article is marked. A
sample cannot prove that every article matches: with 300 matching articles, the share that
differs is likely below 1% (95% confidence). **Settings → Data & backup → Storage →
Analysis checked by sample** counts the marked articles, and **Confirm them** analyses
them again in the background; a stop keeps the marks of those not yet confirmed.

**Import… → Safety copies** lists the full copies of your library the app took before an
import changed anything, and the copies an encryption that did not finish left beside a
store, each with its size; a copy that may be deleted now has a **Delete** button (the copy made after the last import that completed and was checked stays until a later one has). A leftover copy that may not be
encrypted is overwritten before it is deleted (on an SSD or a copy-on-write file system
the drive may still keep old copies of its blocks). Nothing here can be deleted while an import, restore, backup, snapshot or erase is running; a leftover copy also waits while an encryption runs, and a copy an encryption is still making is never deleted.

**AI installs and airplane mode.** Going offline (airplane mode or the network kill switch)
stops an AI install's download at once; the job says it stopped because the app went
offline and that the install may be incomplete, so run it again once online. An install
started inside the window you allowed for AI downloads may finish after that window's
deadline: the consent says so before you agree, and a bar at the top then shows that it is
still downloading, with **Stop**. Only that download goes on; every other request is
refused.

### 3.10 Help & docs

**What it's for:** reading the documentation **inside the app**, offline. A
left-hand list selects a document (this **User Manual** is the default; the others
go deeper on specific subjects), rendered on the right with **find-on-page**. Open
it from the **?** in the top bar or the command palette ("Open the User Manual"). The
raw API schema is at `/openapi.json`.

---

## 4. Common workflows (how-to)

**Gather news on a topic and search it**
1. **Settings → Advanced → Sources** → confirm relevant sources are enabled (filter by country/tag).
2. **Settings → Advanced → Collection** → just go online: collection runs by itself. To narrow it, open
   **Advanced (legacy)**, set your **Tags / keywords (match any)** and press **Save schedule**. To read one source now, use
   **Fetch feed** under **Legacy: manual ingest**.
3. Search from the **omnibar** → Boolean query → **Export CSV/JSON** if needed.

**Continuously monitor a beat in the background**
1. **Settings → Advanced → Collection** → open **Advanced (legacy)**, set **Languages** and
   **Tags / keywords (match any)**, and press **Save schedule**: the page then shows how many sources match.
2. Go online: collection runs until you stop it or go offline. After a restart, go online again.
3. Optionally enable **Evidence & custody → Auto-log on ingest** so each capture is
   signed as it lands.

**Produce court-/editor-defensible proof of an article**
1. Search for the article(s) from the omnibar.
2. **Export signed evidence** (or **Evidence & custody → Export bundle** for an item).
3. Hand the recipient the bundle and `scripts/verify_evidence.py` /
   `verify_custody.py`; they verify offline, without trusting you or this tool.
4. For independent *time* proof, enable **OpenTimestamps** and anchor the bundle's
   Merkle root (mind the privacy warning).

**Watch a contested Wikipedia article for tampering**
1. **Settings → Wikipedia** → add the page (edition + title), tick **use ORES**,
   **Track now**.
2. Review **Flagged changes**; open **Diff** on anything suspicious.

**Track a commodity price against news**
1. **Commodities** — the curated feeds already update automatically in the background;
   for a page-specific price, add a **price-extraction rule** and **Test** it.
2. Click the series card → read the chart and the **correlation** with a news query.

**Move (or merge) your corpus to another machine**
1. **Settings → Data & backup → Export / Back up…** — pick a destination folder/drive and
   a passphrase; the corpus streams out as encrypted volumes + parity (any size).
2. On the other machine, **Settings → Data & backup → Import…** — point at that folder and
   restore. The restore is additive — it complements that machine's corpus and never
   replaces it, so you can also use it to *merge* two corpora. An older single-file
   `oo-backup-2` needs nothing special: the Import scan finds one nested anywhere in the
   folder you point at and offers it as its own item, so old backups stay restorable.

**Copy the whole folder instead — a first-class way to move or back up**

The in-app tools exist to add things a file copy cannot do (a signed manifest, parity that
repairs a damaged volume, an additive merge of two corpora, a selective restore). They are
not a gate you have to pass. Copying the data folder is a supported path at any size, and it
is the right one for moving a machine wholesale:

1. **Stop the app** — the power button in the top bar, or Ctrl-C in its terminal. This is
   not optional: a copy taken while it runs can catch a half-written WAL.
2. Copy the whole **data** folder (§5.1 — `<app folder>/data/`, or whatever `OO_DATA_DIR`
   points at). Not the app/code folder: the code is re-installable, the data is not.
3. On the other machine, put the folder where you want it and point `OO_DATA_DIR` at it —
   or, on a brand-new install, choose that folder at the first-launch step (§5.1).

The corpus stays encrypted at rest through the copy, and the keys travel inside the folder,
so **the passphrase is the only thing you must bring separately**. Since 2026-08 the local AI
weights live in the data folder too, so a copy carries those as well — which is what makes it
a genuine whole-machine move rather than a corpus-only one.

---

## 5. Technical reference

### 5.1 Where your data lives

Resolved by `src/paths.py`, in this precedence:

1. **`OO_DATA_DIR`** if set (always wins).
2. **Source checkout** — if running from a writable repo (dev/editable/Qubes
   `$HOME` install), data lives in `<repo>/data/`.
3. **Per-user** — otherwise XDG: `$XDG_DATA_HOME/open-omniscience` or
   `~/.local/share/open-omniscience`.

Case 2 is the normal one for an `install.sh` install: the installer clones a
writable tree, so your data is in `<app folder>/data/` and the XDG path in case 3
is never created. That is not a bug when you go looking for it and it is absent.

**Choosing the folder at first launch.** The very first time you start the app —
after the language and legal steps, before you set the passphrase — it asks where
your corpus should live. Keeping the default is one click. If you pick another
folder (an external drive, say), the app creates a folder named **`OOS data`**
inside it and records the choice in `oo.env` at the install root, which
`scripts/launch.sh` reads on every start.

Two things about that step are deliberate and worth knowing:

* **It only appears on a brand-new install.** Once a corpus exists the app refuses
  to change the setting, because it cannot move what is already there: the keys,
  the custody log and the model store would follow the new setting while the corpus
  stayed behind, and the next start would find an empty folder and offer to set one
  up. Moving an existing corpus is the plain folder copy described in §4 ("Copy the
  whole folder instead") — stop the app, copy the data folder, point `OO_DATA_DIR`
  at the copy.
* **Picking another folder ends the setup and asks you to start the app again.**
  Nothing has been created at that point; the folder only takes effect at the next
  start, so continuing in the same session would put the corpus in the old folder
  while the recorded choice pointed at the new one.

You are told, not blocked, if the folder is unusual: a folder that already holds a
corpus (continuing opens it rather than creating a new one), a RAM-backed
filesystem (anything written there is lost on restart), or little free space, with
the number. Only a folder the app genuinely cannot write in is refused.

**If the drive is unplugged.** A folder chosen this way gets a small marker file,
`.oos-volume`, whose id is also recorded in `oo.env` (`OO_DATA_VOLUME_ID`). The app
reads it every two seconds while it runs. If the drive goes away:

* The app records the disconnection on the internal disk (under
  `~/.local/state/open-omniscience/`, since it cannot write to the missing drive).
  The diagnostics bundle carries that log, and the next start names it when it
  explains how the previous session ended.
* Collection pauses and a window asks you to reconnect the drive within 30 seconds.
  If the same drive comes back, the app restarts to reopen your data (an encrypted
  corpus asks for its passphrase again). It cannot simply carry on: the database
  connection is fixed when the app starts.
* After those 30 seconds, a second countdown closes the app cleanly in 30 more
  seconds; **Close now** does it at once. Reconnecting during this second countdown
  still restarts the app instead.
* Whatever was being written in the last moments before the unplug can be lost. The
  database itself stays consistent: SQLite rolls back an unfinished write the next
  time it opens.

If you start the app while the drive is not connected, it does not create an empty
folder in its place: it shows a "your data drive is not connected" page, checks
again every few seconds and opens the app as soon as the drive is back. A different
drive mounted at the same path is recognised as different (its marker does not
match). If you deleted the folder on purpose, remove the `OO_DATA_DIR` and
`OO_DATA_VOLUME_ID` lines from `oo.env` to start again with a new, empty corpus.
The emergency wipe does this for you. If the system mounts the drive at a new path
after a replug, the app cannot find it there: close it, and point `OO_DATA_DIR` in
`oo.env` at the new path.

In that directory you'll find: `open_omniscience.db` (the corpus, SQLite/WAL),
`app_settings.json` (theme, result limit), `custody_settings.json` (custody
preferences), custody keys, downloaded Wikipedia dumps, any `pre-restore-*.db`
snapshots, and `models/` — the local AI weights, which live inside the app's own
data directory rather than in each backend's home:

| path | what |
| --- | --- |
| `models/ollama/` | Ollama's model store (`OLLAMA_MODELS` points here) |
| `models/huggingface/hub/models--<org>--<name>/` | vLLM's weights, one folder per repo (`HF_HOME` points at `models/huggingface`) |
| `cache/` | The vLLM server's compute caches — Triton kernels, torch Inductor, the CUDA JIT cache, vLLM's own cache and config roots. Built on first run, safe to delete (it is rebuilt), and can reach several GB |
| `vllm_start_attempts.jsonl` | Every vLLM server start and every exit, with the failure's own words. Kept **here** rather than inside the vLLM environment so that reinstalling vLLM — the first thing most people try when a server will not start — does not delete the record of why it was failing |
| `vllm_failed_starts/` | The complete log of each of the last few **failed** starts. The live server log is overwritten by the next attempt, and a retry loop overwrites it within a minute, so a copy is taken the moment a start is seen to have failed. A few hundred KB at most |

Setting `OLLAMA_MODELS`, `HF_HOME`, or any of the cache variables
(`XDG_CACHE_HOME`, `TRITON_CACHE_DIR`, `TORCHINDUCTOR_CACHE_DIR`,
`CUDA_CACHE_PATH`, `VLLM_CACHE_ROOT`, `VLLM_CONFIG_ROOT`) yourself always wins —
the app re-exports your value rather than overriding it. The redirect applies to
the **server** only: installing vLLM still uses pip's normal wheel cache, so
reinstalling does not re-download several GB it already has. Weights downloaded **before** 2026-08-04 are
still in Hugging Face's own `~/.cache/huggingface/hub/`; Settings → AI reports
them and names where to move them, and nothing is moved or deleted for you.

### 5.2 Environment variables

> **Honesty note:** this table lists the operator-facing essentials — it is **not** every
> environment variable the code can read (an audit counted ~259 environment-variable
> references in the codebase). A variable missing from this table is the manual’s
> brevity, not a claim that the variable does not exist.

| Variable | Purpose |
|---|---|
| `OO_DATA_DIR` | Override the data directory (see above). |
| `OO_HOST` / `OO_PORT` | Bind address/port (default `127.0.0.1:8000`). **Warning: an address other than `127.0.0.1`, `localhost` or `::1` gives every device that can reach it full control of the app, with no login** (read the corpus, change settings, restore a backup, erase the data): the app never checks who is asking. Use it only on a network where every device is yours; the startup log repeats this warning. |
| `OO_AUTOSEED` | Seed the worldwide catalog on first run (default on; `0` to disable). |
| `OO_NO_SCHEDULER` | Set `1` to never autostart the background scheduler; the app then boots online instead of in airplane mode. Airplane mode's socket guard is installed either way (only `OO_AIRPLANE_SOCKET_GUARD=0` leaves it out), so turning airplane mode on later still blocks outside connections at the socket (the few residuals are listed in SECURITY.md). |
| `OO_NO_INDEX` | Set `1` to skip automatic Insights indexing. |
| `OO_TRIM_CLOSING_TAIL` | Set `0` to keep closing "follow us" lines at the end of a newly collected article (default on: they are cut before the article is stored; stored articles are never changed). |
| `OO_CUSTODY_ON_INGEST` | Legacy default for auto-logging custody on ingest (the UI preference overrides it once saved). |
| `OO_KEY_PASSPHRASE` | Encrypt custody private keys at rest (AES-256-GCM via scrypt). Without it, the database passphrase wraps them; with neither, keys are written `0600` in the clear and reported honestly as `plaintext-0600`. |
| `OO_FETCH_TIMEOUT` / `OO_FETCH_MIN_INTERVAL` | Tune the ethical fetcher's timeout and per-host minimum interval. |
| `OO_LLM_MODEL` / `OO_OLLAMA_URL` (or `OLLAMA_BASE_URL`) | Default local model and Ollama endpoint. |
| `OO_ALLOW_BIG_SCANS` | Set `1` to run the whole-corpus background scans on a machine below the memory floor (see [Memory on a small machine](#55a-memory-on-a-small-machine--the-one-real-ceiling)). The verdict then reports that you overrode it. |
| `OO_CKPT_GATE_TIMEOUT_S` | How long the between-pass WAL checkpoint waits for the single-writer gate before recording an honest skip and moving on (default `30`). `0` restores the old unbounded wait (the storage guard's own checkpoint still waits at most 30 s for the write gate, on a thread of its own, so a forced resume stays watched). |
| `OO_STORAGE_GUARD` | Set `0` to switch the storage guard off (no sampling, no pause). The guard pauses collection by itself when the database's write-ahead log has grown past a limit sized from your machine or the drive is nearly full, and resumes by itself; "Resume anyway" in the notice forces collection on while the limit still holds, and ends by itself if free space falls too low or cannot be read, if a write fails for lack of space, or if a second limit is crossed. The same pause holds the background re-index that finishes an interrupted import and the one-time build of the article list's indexes while it lasts (their task-manager rows say so, and they carry on by themselves; "Resume anyway" forces collection on, not these). |
| `OO_DAMAGE_GUARD` | Set `0` to switch off the pause that follows a database report of damage in one of your data files (the report itself is still recorded in `database-damage.json` in your data folder, and the notice then says the pause is off). Without it, a file the database calls damaged is not written to by collection, the housekeeping steps or the Wikipedia lane (each only for its own file) until you start collection again (the Wikipedia file: until you turn Wikipedia fetching off and on again). A pause the start-up check set (see `OO_BOOT_VERIFY`) ends only when the tables the check named read clean again; any other pause ends, and stops again at the first failed read if the damage is still there. Independent of `OO_STORAGE_GUARD`. |
| `OO_BOOT_VERIFY` | Set `0` to switch off the check of your data files that runs at start-up, while the app is still offline, after an unexpected stop (and after an earlier check was left unfinished or found damage): each table is read once with SQLite's `PRAGMA quick_check`, one table at a time, on a read-only connection, so the check writes nothing of its own. A table, the list of tables or the page check that reports damage is read a second time on a new connection and counts as damage only when the second read agrees: a second read that differs, or cannot be made, leaves it unchecked with the reason, and nothing is paused or repaired because of it. On an encrypted file, when a table could not be answered for (SQLCipher raises a generic error for many damaged pages), it also asks SQLCipher's own page check once (`PRAGMA cipher_integrity_check`, about a second per 230 MB) and records which pages fail their authentication (a file larger than 4 GiB is not given to that page check, because it reads the wrong bytes past that point; the record says so and the file is not called clean); a file with failing pages is damaged, and a file whose pages all pass is still not called clean while a table is unanswered. A page it could not read at all (a drive that fails) is counted apart and is not by itself a finding, and quitting while that check runs does not use up one of the three tries. Collection waits until it ends; a file it finds damaged is paused (see `OO_DAMAGE_GUARD`), and starting collection again reads the tables it named once more before releasing the pause (for the Wikipedia file, turning Wikipedia fetching off and on again does). A check that cannot finish is not tried again after three starts in a row, and the app says so (the hold lasts through every normal start until the app next stops unexpectedly, which is a new reason to check); that never clears a finding: a file an earlier check found damaged stays paused until the tables it named read clean (or the file is replaced). Each file's result is in `database-damage.json` in your data folder. |
| `OO_BOOT_REPAIR` | Set `0` to switch off the repair of a damaged library file (and, with it, the removal described below). By default, when the start-up check (see `OO_BOOT_VERIFY`) reads a table of your library file as damaged, the app repairs the file at that start, while it is still offline and before collection writes anything: it copies every row it can still read, table by table, into a new file beside it, rebuilds the indexes and the search index, checks the new file with the same per-table read, and only then switches to it. Rows on pages that could not be read are not in the new file; the notice says how many entries were copied and how many could not be read, and which tables they were in. Rows whose parent row could not be read are kept, never removed, and counted per table; where a table would otherwise hand the number of a lost row to the next row saved, the repair adds ONE placeholder row marked «(lost …)» at the highest lost number (it is a visible row, and the search index finds it under that mark), and the notice names those tables. Anything the app saves waits while it works (the repair needs the write gate, which is on by default: with `OO_WRITE_GATE=0` it declines and says so), and if something was nevertheless saved to the file while the copy was made, the copy is discarded and made again at the next start rather than switched in over that save. It needs the free space of the whole file plus its log plus the reserve the disk guard keeps, and a drive that can give a file a second name (a hard link); it says which of those is missing and changes nothing when it is. Only the library file is repaired, and only after this start's own check found damage: the Wikipedia and law files are paused as before but not repaired, a file found damaged while the app runs is checked at the next start and repaired then if the check confirms it, and a table the check could not read is not a finding. **The damaged file is kept, not deleted:** the repair gives it a second name beside the new file, `<name>.damaged-<date and time>.<ending>` (with its log under the same name and `-wal`), because it may still hold rows the copy could not read, for a recovery tool. **The app removes that one file 30 days after the new file first read clean**, at the first start on or after that date, never while a repair or a check is running or while the library is reported damaged again; the repair notice and the Diagnostics zip say how big it is, where it is and the date, and after the removal say that it was removed and how big it was. If the drive itself could not read a page of your library file (the notice says how many pages), the app does not remove that file at all, because a failing drive may be why the pages could not be read: it stays until you remove it yourself, and the notice says to check the drive. With `OO_BOOT_REPAIR=0` the removal is off and the notice says so. You can remove it yourself at any time. It deletes only the file the repair set aside (it must be in your data folder, a plain file, under that exact name and the same file as the repair recorded) and nothing else; if any of that does not hold it removes nothing, says so, and does not try again. A repair that began and did not end is tried again at the next start; two starts in a row that ended mid-repair are not followed by a third until the app is updated (the record is `database-repair-attempt.json` in your data folder). The record of every repair (the date, the counts, the file's name and, once it happens, its removal) is in `database-damage.json`; it keeps the last ten, and a kept file whose record has aged out of those ten is never removed by the app. |
| `OO_ARTICLE_INDEXES` | Set `0` to leave the article list's two indexes unbuilt. By default the app builds them once, at the first start after an update, while it is still offline: one for the language filter and one for sorting by title, so both stay fast as the library grows (they take about 190 MB per 1.5 million articles). On a big library on a slow drive the build can take a few minutes; it shows in the task manager as "Building the article list's indexes", anything the app saves waits until it is done, and it needs two things it measures first and says so about, without starting, when either is short: about 400 bytes of free space per article on the drive your data file is on, and memory for the sort of the titles (about 300 bytes per article, held in memory and never written to a temporary file, plus the free memory the app always keeps for itself; it says the numbers). A start that ends mid-build begins it again; two starts in a row that end mid-build (the computer ran out of memory or power) are not followed by a third try until the app is updated, because a build that itself brings the app down must not become a start that never finishes (the record of it is `article-indexes-attempt.json` in your data folder; deleting it lets the app try again, and quitting the app in the normal way gives the attempt back). With the switch off, or after a refusal that repeats, each start spends a fraction of a second comparing the database's version with its tables. With the switch off the list works as before, only slower on those two choices. |
| `OO_WAL_HIGH_MB` / `OO_DISK_RESERVE_MB` | Replace the storage guard's two derived limits with a number of MB: the write-ahead log size at which collection pauses, and the free space below which it pauses (default: sized from your machine; the limits are shown in the notice the guard shows in the task manager while it holds collection). |
| `OO_STORAGE_GUARD_TRIP_AFTER` / `OO_STORAGE_GUARD_RESUME_AFTER` | How many consecutive samples (about five seconds apart) engage and release the guard (default `2` and `2`). |
| `OO_WRITE_GATE_WARN_S` | Log a warning, with the holding thread's name and one stack, when a single write holds the gate longer than this (default `60`); the warning is written when the hold is noticed, so its figure is at least the threshold and not the hold's length. When such a hold ends the log gets a second line, `write gate released after 61.3s by 'name'` (the real length, to a tenth of a second, in place of 61.3; holds under one second never get it). `OO_WRITE_GATE_WATCHDOG=0` turns the watch off entirely. |
| `OO_REINDEX_HOLD_TARGET_S` | How long a batch of a re-index may hold the single-writer gate before it commits and lets a waiting writer in (default `10`). It applies to the background re-index of imported articles, to the whole-corpus re-index job (when `OO_REINDEX_COMMIT_BATCH` is above 1) and to the re-index that ends a restore. It commits earlier still, at the next article after another write queues behind it, once the batch has held the gate for at least one second (so a hold can run past the target by the article in flight and the commit, and a writer that is always queued costs the re-index about one commit a second rather than one per article). The batch width (`OO_IMPORT_REINDEX_COMMIT_BATCH`, `OO_REINDEX_COMMIT_BATCH`) stays the ceiling, and at a width of `1` every article commits by itself, so there is no batch for the target to end early (the restore's report and the re-index job's progress still name the target in force). `0` is the old rule: commit only at the batch width. A value that is not a number of seconds at or above zero keeps the default. |
| `OO_HEAVY_TAIL_WAIT_S` | How long the Home-briefing recompute and the background housekeeping lane wait for each other rather than running at once (default `900`). `0` waits indefinitely. |
| `HTTPS_PROXY` | Route outbound traffic (e.g. OpenTimestamps) through a proxy/Tor. |

### 5.3 Optional extras

Install with `pip install -e ".[extra]"`:

- **`analysis`** — statistics, keyword/entity analytics, market correlation.
- **`nlp`** — spaCy models for real named-entity recognition in Insights.
- **`pqc`** — post-quantum ML-DSA signing for Chain of custody.
- **`timestamping`** — OpenTimestamps (Bitcoin) anchoring.
- **`dev`** — test/lint tooling.

If an extra is missing, the dependent feature **degrades loudly** (a clear error or
a `503`, an honest "not installed" status) — it never silently fakes the capability.

### 5.4 The HTTP API

The app is a FastAPI server on `127.0.0.1:8000`; the web UI is a single
dependency-free `index.html` served at `/`. The machine-readable schema is at **`/openapi.json`**. The interactive Swagger (`/docs`) and ReDoc
(`/redoc`) pages are **off by default**: they make the browser fetch scripts, styles and a font from third-party
hosts, so a developer who wants them starts the app with `OO_API_DOCS=1`. Prometheus metrics at `/metrics`. There is **no authentication** by design
(loopback-only, single user). About seventy of the routes carry a **rate limit**, chosen by
how costly each one is (for instance 100/hr for a heavy read, 50/hr for a write or an export,
20/hr for a delete, 10/hr for a bulk import); the rest carry none. A call from this machine's own
UI (loopback) gets ten times each limit. Past a limit the answer is `429` with `Retry-After`.

**Every request that changes something** (`POST`, `PUT`, `PATCH`, `DELETE`) must carry the app's per-start action token in the `X-OO-Action-Token` header, or it is refused with `403`. The app's own pages and the terminal panel send it; a script reads it first from `GET /api/legal/action-token` and reads it again after the app restarts. `docs/QUICKSTART.md` shows the one shell line.

A condensed inventory (see `/openapi.json`, or `/docs` with `OO_API_DOCS=1`, for the authoritative, always-current schema and
`docs/ARCHITECTURE.md` for prose):

**Core & search** — `GET /api/health`; `GET /api/articles` (FTS + filters);
`GET /api/articles/export` (csv|json); `GET /api/articles/{id}/view` (offline HTML);
`GET /api/sources`.

**Ingestion** — `POST /api/sources/seed-defaults`;
`POST /api/sources/{id}/ingest`; `POST /api/sources/{id}/ingest-email` (IMAP);
`POST /api/ingest` (single URL).

**Sources & catalog** — full CRUD under `/api/sources/…` (incl. batch ops, groups,
tag-based groups, metadata, discovery, YAML import/export, stats, search); CSV
catalog at `/api/catalog/sources`, `/export.csv`, `/template.csv`, `POST /import`.

**Scheduler** — `GET /api/scheduler/status|config|targets`;
`PUT /api/scheduler/config`; `POST /api/scheduler/start|stop|run-now`.

**Database & backup** — `GET /api/database/stats|coverage|countries`;
`GET /api/database/backup` (raw `.db` snapshot; under a name you listed in `OO_ALLOWED_HOSTS`, a request that names no page it comes from must add the header `X-OO-Download: 1`, as `curl -H "X-OO-Download: 1" …` does; typing the address in a browser, or opening a bookmark, on a plain-HTTP name of that kind sends nothing a browser would add on loopback or HTTPS, so it is refused there). Backups are **created** by the streaming
engines: the Export dialog's one job at `POST /api/backup/export/start` (+ `/pause`, `/resume`,
`/cancel`, `GET /export/status`), which writes the encrypted volumes+parity and the large-data
folder copy. Every restore, a volume set or an older single-file archive alike, goes through the
**Import queue** and is the **additive merge**: `POST /api/backup/import-queue/start`
(+ `/stop`, `/clear`, `GET /import-queue/status`); `GET /api/backup/v2/batches` lists what earlier
imports added. (`POST /api/backup/v2/volumes/start` and `/folder/start` still answer for a script
that calls them; a volume destination that already holds anything gets the backup in a fresh dated
`YYYYMMDDHHMM_OpenOmniscience_Backup` subfolder, so an earlier backup there is never written over, and
`GET /volumes/status` names the folder written; the volume `/restore` and `/cancel` have no button.) *(The destructive `POST /api/database/restore` and
`/api/safety/restore/encrypted` were removed.)*

**System & network** — `GET /api/system/vitals|network|interfaces`;
`POST /api/system/network` (airplane toggle); `GET /api/system/doctor|lock-state`;
`POST /api/system/unlock|create-db|encrypt-db`. **Jobs / task manager** —
`GET /api/jobs`; `POST /api/jobs/dumps/reorder`; `POST /api/jobs/{id}/cancel`.

**World map** — `GET /api/timemap` (space-time signals; `?kinds`, `?start`/`?end`
fractional-year window, `?hazards`, `?articles`, `?mentions`, `?days`); `GET /api/timemap/range`.

**Article date tags** — `GET/POST /api/article-dates/article/{id}` (list / extract);
`POST /api/article-dates/{tag_id}/confirm|reject`; `POST /api/article-dates/index`;
`GET /api/article-dates/by-date`.

**Insights** — `GET/PUT /api/insights/filter`; `POST /api/insights/exclude|include`;
`GET /api/insights/status`; `POST /api/insights/reindex`;
`GET /api/insights/top|trending|trend|associations|context|map`; corpus-wide
**When×Where×Who** rollups at `GET /api/insights/who|where`.
**Framing** — `GET /api/framing`.

**Search (omnibar)** — `GET /api/search/omni` (index-backed federation over articles,
keywords, sources, watched Wikipedia and tracked law).

**Links** — `GET /api/links/shared` (which member articles share outbound links, with
independence notes); `GET /api/links/preview` (local link-preview extraction).

**Agenda events** — `GET /api/events/calendars|feeds|imported`;
`GET /api/events/astronomy` (locally-computed moon phases — new, first quarter, full, last quarter — + equinoxes/solstices, verified vs
almanac) and `GET /api/events/climate` (bundled El Niño dataset). **Weather context** —
`POST /api/weather/context` (corpus-driven Open-Meteo reanalysis slices, consented).

**Markets & commodities** — `/api/markets/rules` (CRUD + `/run`),
`/api/markets/overview|series|feeds`, `/api/markets/feeds/{key}/import`,
`/import-all`, `/import-url`; `/api/commodities/{symbol}/prices` (+ `/import-csv`,
`/correlation`).

**Governments** — per-country World Bank indicators + the choropleth map, read-only
except the one consented fetch: `GET /api/governments/indicators|map|country/{iso}`;
`POST /api/governments/load-standard` (+ `/load-standard/status`, a background job).
**World law** — tracked statutes/gazettes/IP records, a research mirror (never legal
advice): `GET /api/law/status|documents|documents/{id}|documents/{id}/view|changes`;
`POST /api/law/documents` (add a document by URL — fetched immediately);
`DELETE /api/law/documents/{id}` (stop tracking; history is kept); `POST /api/law/track`
(fetch every watched document now) and `/api/law/seed` (re-seed the worldwide catalog).
A tracked document becomes a first-class, searchable corpus article (When×Where×Who,
keywords) alongside scraped news, with its amendment history a linked layer.

**Wikipedia** — `GET /api/wiki/status|pages|changes`; `POST /api/wiki/pages`,
`/track-now`, `/pages/{id}/track`; `GET /api/wiki/revisions/{id}`;
`GET /api/wiki/languages` (a **flat, UI-locales-first** list, each option led by the
native name; `region` is kept only as descriptive metadata — no continent `groups`;
`?scope=dumps` adds inline `~GB` size estimates); dumps under `/api/wiki/dumps…`.

**Chain of custody** — `POST /api/custody/log`; `GET /api/custody/{item}` (+
`/verify`); `POST /api/custody/verify`; `POST /api/custody/export`;
`GET /api/custody/providers`; `POST /api/custody/anchor`;
`GET/PUT /api/custody/settings`; `POST /api/custody/reconcile` (an INGEST entry that
could not be written when its article was stored is queued and written later, at the end
of the next collection pass while auto-log is on, marked late in its own signed metadata --
the Chain of custody tab counts them, and its
"Check for missing ingest entries" button counts older gaps without recording anything
until you press "Record them, marked late"). **Evidence** — `POST /api/reports/evidence`
(+ `/verify`).

**LLM (local Ollama)** — `GET /api/llm/health|models`; `POST /api/llm/generate`;
`POST /api/llm/articles/{id}/summarize|translate`.

**Other** — `/api/analysis/*` (t-tests, correlation, ANOVA, …);
`/api/keywords/*` (extraction utilities); `/api/monitoring/health|anomalies`;
`POST /api/verify/image-metadata` (EXIF/GPS).

### 5.5 Running over Tor

The app works over Tor (Protected fetch mode → a Tor proxy you run), with an
honestly smaller reach — measured, not guessed (live log 2026-06-12: 32 of 50
default sources imported over Tor in one pass):

- **Per-connection refusals are normal, not fatal.** Some hosts refuse some
  Tor exits: in the same run, 21/28 FRED series imported while others failed.
  That is why feed failures carry a **transport-aware verdict** — *refused*
  ("connection refused/reset — over Tor this is often a single exit's
  refusal; a retry frequently lands a different circuit") is not *robots
  disallows* (the host's stated policy, which we honor and never retry or
  evade), is not *dead series* (HTTP 404 — the catalog entry needs a
  replacement; retrying cannot help), is not *unreachable*. Transient
  failures are retried once automatically; the **Retry failed feeds** button
  re-runs exactly the honestly-retryable ones.
- **A host's Tor block is the host's choice.** We surface it; we never evade
  robots, blocks or CAPTCHAs. Prefer Tor-tolerant official endpoints where
  they exist.
- **Model downloads don't work over Tor.** Ollama pulls its models over the clear
  internet through its own process (install/pull from **Settings → AI**); a working
  clearnet path is a stated prerequisite for downloading a model. Once pulled, inference
  is loopback and unaffected. *(A packaged offline LLM kit is planned, not yet shipped.)*
- **If the vLLM install aborts part-way**, it is nearly always a download timing out
  on one of the very large wheels — torch alone is around 500 MB. The message names
  it, and already-downloaded wheels are cached, so starting the install again resumes
  rather than beginning over. On a link slow enough to keep failing, raise
  `UV_HTTP_TIMEOUT` (in seconds) before launching the app.
- **If the vLLM server starts and dies repeatedly**, the reason is recorded whether or
  not you were watching: every start and every exit goes into
  `vllm_start_attempts.jsonl` with the failure's own words, and the complete log of
  each of the last few failed starts is kept in `vllm_failed_starts/` — both in the
  data directory, so reinstalling vLLM does not erase them. Both ride the
  **Diagnostics → all diagnostics** export, so the answer is in the bundle rather than
  something to catch live.
- **Anonymity remains yours to manage**: Protected mode cannot guarantee
  anonymity — you run and trust the proxy; the app's part is routing its web
  fetches through it with a generic User-Agent, except in its API and dump
  requests to Wikimedia's servers, which still name the tool (Wikimedia's API
  policy asks for it). The newsletter mailbox pull and OpenTimestamps
  anchoring connect directly; the local-AI downloads are refused while protected
  mode is on.

---

### 5.5a Memory on a small machine — the one real ceiling

The app already shrinks itself on a small box: below **4 GB of RAM**, or with
under **1 GB free**, it uses a smaller database cache and fewer pooled
connections, caps how many sources it fetches at once, and **pauses the
whole-corpus background scans** (source qualification). It tells you so, with the
numbers, beside the collection state in Settings → Advanced → Collection.

**Say the cost out loud:** on a machine with a large corpus and little free
memory this can mean source qualification never runs there. That is the cost of
the setting, not a failure. To run them anyway, start the app with
`OO_ALLOW_BIG_SCANS=1` — the verdict then reports that you overrode it, and it
keeps reporting that the machine is small, because the override changes what the
app *does*, never what it *measured*.

#### A heavy view stops before it can take the app down

The heavy analytics reads (most Insights views, the Observatory, most-cited
sources, the diagnostics bundle) already run under a time limit. They also
watch available memory while the database hands them rows. If it falls to the
memory guard's floor (**256 MB** by default, `OO_MEM_GUARD_AVAIL_MB`), the read
is stopped and the view says why, with the numbers: *"stopped this read after
12s: the machine was nearly out of memory (180 MB available, at or below the
256 MB floor the memory guard uses) ..."*. A read asked for when memory is
already that low does not start, and says *"did not start this read"*
instead. Open the view again once memory has recovered; nothing was lost,
because a read changes nothing.

**What it does not do:** it is a stop, not a cap. It sees what grows while rows
are being read, which is where a view that loads a whole table grows, and
nothing else. `OO_READ_MEMORY_STOP=0` turns it off without touching the guard.

#### When memory stays exhausted, the app stops itself and says so

The memory guard pauses new collection when memory is short. A pause does not
give back what the app already holds, so on a small machine memory can stay at
the floor for many minutes and then the operating system kills the app with no
word of why. The app now ends itself instead. It does so only when **all** of
this holds: the guard has been engaged for the whole of the last **5 minutes**
(`OO_MEM_STOP_WINDOW_S`), at least nine in ten of its readings were at or below
**64 MB** available (`OO_MEM_STOP_AVAIL_MB`), none was above 128 MB, no gap between
readings was longer than a tenth of the window (30 s), and this app holds at least a third of
the machine's memory (if something else holds it, stopping would free nothing,
and the app does not stop). A recovery, even a brief one, or pressing start or
resume empties the window.

Before it stops, it keeps what it knows: a snapshot of what every thread was
doing, a line in the session ledger, and `memory_stop.json` beside your data
(numbers and step names, at most 8 KB). Then it ends through the same path as
the power button. Your saved data is not touched; it first waits up to a minute
for an import run, a background job holding the corpus, or a database write in
progress to finish (a restore or a data-drive move is recorded as in progress but
not waited for as such), says in the record if one still was, and whatever could
not finish in that time is not finished.
While it runs, the task
manager says *"The app is stopping itself because memory stayed exhausted"*.
At the next start the System tab's **Sessions** row reads *"Stopped itself —
memory stayed exhausted"* (hover for the caveat), a one-time message says the
same, and the Diagnostics zip carries the record. **What ends is what was
running; you start it again.** `OO_MEM_STOP=0` turns the stop off and leaves the
pause.

#### Why the app cannot simply cap its own memory

There is no honest way for a program to enforce a memory ceiling on itself:

- **`RLIMIT_RSS` is ignored by Linux.** It exists in the API and does nothing.
- **`RLIMIT_AS` caps *address space*, not memory in use.** Libraries this app
  uses (DuckDB, numpy) reserve far more virtual address space than they ever
  touch, so an address-space cap raises `MemoryError` in unrelated code long
  before the process is actually large. The app deliberately sets neither, and a
  test fails the build if one is ever added.

#### The ceiling that does work: run it in a cgroup

On Linux with systemd, start the app with a hard memory limit:

```bash
systemd-run --user --scope -p MemoryMax=3G -p MemorySwapMax=0 \
  ~/open-omniscience/scripts/launch.sh
```

**What this buys, honestly:** it converts a *desktop freeze* into a *clean app
restart*. Without a limit, a machine that runs out of memory swaps until it is
unusable for everything — the browser, the terminal, the desktop — and you may
have to power-cycle it. With a limit, the kernel kills **this app** instead, and
only this app.

**What it costs:** the app is killed, mid-work, with no chance to tidy up.

**Why your corpus is safe anyway:** the database runs in WAL mode with
`synchronous=NORMAL`, so a kill can only lose work that was never committed.
Everything committed is on disk, and the write-ahead log is replayed the next
time you unlock. **Nothing you had already collected is lost.**

A **backup** interrupted this way is a different matter: it is left incomplete.
It is not silently trusted, though — every volume carries a checksum in the
manifest, and the backup's own verify step checks all of them and names the ones
that are missing or do not match. Run a verify (or simply take the backup again)
before relying on one that was interrupted.

Pick `MemoryMax` at roughly **60–75 % of total RAM**, leaving room for the
desktop and the browser. `MemorySwapMax=0` is the half that stops the thrash:
without it the app can still swap the machine into a crawl before the limit is
reached.

If you are not on systemd, the same is available through Docker/Podman
(`--memory=3g --memory-swap=3g`) or a plain cgroup v2 `memory.max`.

#### After a crash: what the next start can tell you

When the app is killed or crashes, the launcher window now stays open and says
how it ended: `SIGKILL` is the usual mark of a low-memory killer. An ordinary
stop (the app's own Stop button, closing the window, logging out) closes the
window as before.

The next start then says how the previous session ended, under **Settings →
Advanced → Diagnostics → session forensics** and in `session-forensics.json`
inside the Diagnostics archive, from whichever of these witnesses answered:

- the launcher's record of the exit status (`diagnostics/launcher_exits.jsonl`);
- the kernel log, which names the kernel's own out-of-memory kills;
- the log lines of the user-space memory killers (systemd-oomd, earlyoom,
  nohang) and of systemd-coredump that name the app. These never appear in the
  kernel log, and systemd-oomd names the app's cgroup rather than its process;
- a crash trace of every thread when native code aborts
  (`diagnostics/crash_trace.log`).

The log reads are local and read-only, and they keep only lines about this app.
`OO_NO_KERNEL_LOG=1` turns them off; `OO_CRASH_TRACE=0` turns off the trace.
The memory killers write to the system journal, which only members of `adm` or
`systemd-journal` (`wheel` on Fedora) can read; when yours cannot, the report
says so instead of calling the log empty. With no witness at all, the report
says the end is unknown, never that it was clean.

The same report says what the memory was made of at the session's peak. When
that peak came with memory already too short to read the C heap safely, which is
usually the case just before an out-of-memory crash, it also shows the newest
earlier peak that did read it, with that peak's own size and time. It also says
what every thread was doing (its name, the app code it was running and the CPU
it used) at two kinds of moment: when available memory fell below 15% of RAM
(at most 1 GB), first at the crossing and again at each new low, and when the
app created a million or more Python objects within five seconds, at most once
every five minutes. The newest eight snapshots are kept in
`session_pressure.json` in the data folder, and they stay on this computer like
the rest of the diagnostics.

## 5.6 Known limits & honest disclosures

Honesty by construction means stating what the tool *cannot* tell you, not only
what it can. These are the standing limits of the methods (audit-07 "disclosure
sweep"). None is a bug; each shapes how to read a result.

- **Keyword/trend counts are lexical, not semantic.** They measure how often
  words appear, not what was meant. Negation ("not a crisis"), quotation,
  sarcasm and irony are counted at face value. Volume is coverage, never
  importance or truth.
- **Sentiment/tone is VADER, an English-lexicon method.** Scores for non-English
  articles are unreliable; the Sentiment and Framing surfaces disclose this and
  show the English-scored share. Tone is a measurable signal, never a verdict
  that an outlet is biased.
- **LLM summaries/translations are model artifacts.** A local model can be
  fluent and wrong. Every generated cell is labelled "verify against the stored
  article"; treat its output as a lead, and check it against the original text
  you collected.
- **A long article is split, not cut.** A model's context window is finite. When
  you ask for a summary or a translation of an article that does not fit, the
  app splits it at paragraph boundaries and runs every part — a translation is
  the parts joined, and a summary is the parts summarised and then summarised
  together. Either way the result says so ("translated in N parts", "hierarchical
  summary over N parts"), because a two-step summary is a different artifact from
  a one-pass one and you should know which you are reading. It never quietly
  stops partway: a truncated translation looks exactly like a complete one.
  Background sweeps (the who/where/when extraction) DO truncate long articles, and
  record that they did — "analyzed the first N of M characters" — so a thin
  extraction is never mistaken for a thin article.
- **Background AI is one lane, and your work comes first.** The sweeps you enable
  run one at a time on the single local backend rather than competing for it.
  Anything you ask for yourself — a bulk translate, a manual sweep run — pauses
  that lane for its duration and it resumes on its own afterwards; nothing loses
  its place. On a machine where local inference is impractical the lane is off by
  default, with the reason stated, and you can still turn it on.
- **The app is text-only.** It analyses article text. Images carry EXIF/metadata
  honesty only (no forensic/deepfake claims); there is no audio or video
  analysis. A claim that lives only in a video or image is outside what the tool
  can see.
- **Japanese and Thai need the optional `[segmentation]` extra.** Keyword extraction
  relies on whitespace tokenisation unless a word segmenter is installed. Chinese is
  segmented on every install (jieba, a core dependency since 0.4); Japanese and Thai keyword
  analysis is effectively non-functional without the extra (janome, pythainlp), even
  though the interface ships in those languages, and Japanese search is split into words
  only with the extra's sudachipy. The **managed** set
  (space-segmented, with a stoplist) is defined in
  [`src/analytics/managed.py`](../src/analytics/managed.py); the *analytical depth* per
  language varies, and unsegmented scripts are the largest current gap.
- **Permissive-host survivorship bias.** Because robots.txt is fail-closed, the
  corpus over-represents sites that *allow* crawling and structurally
  under-represents paywalled or crawl-restrictive journalism. This cannot be
  "fixed" ethically — it is mitigated by preferring official APIs/archives and is
  disclosed here so you read coverage accordingly.
- **Your record begins when you started collecting.** Trends and "rising" signals
  are bounded by your collection window; the tool has no history from before you
  began. Wikipedia dumps and (future) archives extend the past; otherwise read
  early-corpus results with the n-shown caveats.
- **Wikipedia carries its own systemic biases.** Watched/ingested Wikipedia
  imports the well-documented editorial and coverage skews of each edition.
  Per-edition sources (`xx.wikipedia.org`) keep it filterable, and it is
  triangulable like any other source — never an oracle.
- **Catalog selection bias is measured, not hidden.** The source catalog is a
  human-curated, de-US-centring-in-progress set; the **World coverage** view
  shows which countries are and aren't represented so you can see the shape of
  what you are (and aren't) collecting.

---

## 6. Troubleshooting

- **The page won't load.** Confirm the process is running and bound to
  `127.0.0.1:8000` (or your `OO_HOST`/`OO_PORT`). The header health pill turns
  `offline` if the API isn't reachable.
- **Search is empty.** You haven't collected yet — **go online** with the airplane
  button (one consent popup) and collection starts automatically; the manual path is
  **Settings → Advanced → Collection → Fetch feed**.
- **An ingest stored nothing.** That's often correct and ethical: the page may be
  blocked by `robots.txt` (fail-closed), rate-limited, a duplicate, or have no
  extractable body. The result tally tells you which.
- **Insights/Markets controls are missing or erroring.** The `[analysis]` extra
  isn't installed — re-run `install.sh` (the analysis extra installs by default).
- **LLM pill says offline.** Ollama isn't running/reachable; start it or set
  `OLLAMA_BASE_URL`. Summarise/translate return a clear `503` when unavailable.
- **Custody shows "requested, library not installed".** Install the `pqc` and/or
  `timestamping` extra; the effective state will flip once the library is present.
- **Restore refused my file / the preview won't Apply.** By design — it must be a
  genuine Open Omniscience backup, and **Apply** stays disabled if the staged
  verification fails. Your current corpus is untouched either way; restore only ever
  *adds*, never replaces.
- **An import stopped before reading a backup.** The import first copies the backup's library to a private staging
  file and works on that copy. If the copy cannot be used, that backup is not imported and nothing from it reaches
  your library. In an import of several backups the next ones go on, and backups merged just before it and not yet
  saved are imported again by themselves in the same import. After a Stop they are not: the list says which, and
  importing them again is safe. The message gives the reason; three of the possible ones are:
  - "The staged copy of the backup was open elsewhere in this app, so nothing was read from it.": another part of
    the app still had the copy open. It may let go in a moment, or only when the app restarts. The app does not
    retry by itself.
  - "Another program is using the staged copy of the backup.": another program holds the copy. Close it, then
    import again.
  - "The backup's copy could not be prepared for the import, so nothing was read from it.": the app could not make
    the copy ready, for example because this system gives it no way to check which files it has open.
- **Wikipedia dump is huge.** `enwiki` is tens of GB. Use **Estimate size** first;
  most editions are far smaller, and you don't need a dump for change-tracking.

---

## 7. Glossary

- **Corpus** — your local SQLite database of gathered articles.
- **Provenance** — the stored origin of each item (source, URL, canonical URL,
  content hash, fetch time) used for dedup and trust.
- **FTS5** — SQLite's full-text search, powering Boolean queries.
- **Ethical fetch** — the single, robots-respecting, rate-limited fetch path.
- **Chain of custody** — append-only, hash-chained, signed log proving an item's
  integrity, provenance and time.
- **Evidence bundle** — a signed, Merkle-rooted, offline-verifiable export of
  selected articles.
- **OpenTimestamps** — a way to anchor a hash into Bitcoin as independent proof of
  "existed no later than" a block.
- **ML-DSA** — FIPS-204 post-quantum signature scheme (used in *hybrid* mode
  alongside Ed25519).
- **ORES** — Wikimedia's ML service scoring edits for damage / good faith.
- **PMI** — pointwise mutual information; ranks how strongly two terms co-occur
  beyond chance (the Insights "mind-map").
- **VADER** — a lexicon-based tone/sentiment scorer (the Insights "framing" view).

---

*See also:* [QUICKSTART](QUICKSTART.md) · [CHAIN_OF_CUSTODY](USER_MANUAL.md) ·
[INSIGHTS](USER_MANUAL.md) · [MARKETS](USER_MANUAL.md) · [WIKIPEDIA](USER_MANUAL.md) ·
[DATABASE](ARCHITECTURE.md) · [API_DOCUMENTATION](ARCHITECTURE.md) ·
[SECURITY](SECURITY.md) · [PRODUCT_SYNTHESIS](DESIGN.md) ·
[OPEN_QUESTIONS](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md).

*© 2026 Ideotion — built for investigative journalism, honestly. GPLv3.*

---

# Feature deep-dives

Reference depth for each tool, consolidated from the former per-feature guides. The tour in Parts 1–6 above stays the quickest orientation; this part is the detail.

**In this part:**
- [The Home briefing — intelligence as honest "cards"](#the-home-briefing--intelligence-as-honest-cards)
- [Source integrity & anti-amplification](#source-integrity--anti-amplification)
- [Shared source annotations — signed, portable, federated by trust](#shared-source-annotations--signed-portable-federated-by-trust)
- [Insights — keyword & entity analytics](#insights--keyword--entity-analytics)
- [Wikipedia change-tracking](#wikipedia-change-tracking)
- [World law — change-tracking for statutes, gazettes & IP](#world-law--change-tracking-for-statutes-gazettes--ip)
- [Markets: financial, stock-exchange, and commodity/rare-earth intelligence](#markets-financial-stock-exchange-and-commodityrare-earth-intelligence)
- [Chain of Custody](#chain-of-custody)


---

## The Home briefing — intelligence as honest "cards"

> **Status:** `0.06` Phase A (the GUI spine) — shipped and tested. The phased plan
> lives in [`ROADMAP.md` → "0.06 — The Intelligence Layer"](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md); the
> *what & why* in [`ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md).

The **Home** tab is no longer just at-a-glance stats. It is a **triage feed**: the
app gathers and measures in the background, then surfaces *candidate stories* as
**cards — shown on-screen as "Leads"** (this chapter says "card" for the internal
mechanism; the UI label is "Lead"). The app does the gathering; **you judge**. Each card
is **one measurable signal + the evidence links + a caveat**, sorted into an editorial
bucket, and is presented as a **two-sided flip card** (front = the lead; back = caveat +
method + evidence + "Open corpus").

A card **surfaces a signal; it never renders a verdict.** There is no "biased", no
"propaganda", no "true/fake", and — by design and *enforced in code* — **no composite
trust score** (see "Honesty guards" below).

---

### What you see

The briefing groups cards into **buckets** (display order):

| Bucket | Means | Editorial use |
|---|---|---|
| **Rising now** | something is moving / new | lead candidates |
| **Overtold** | sources agree too fast / too uniformly | debunk the chorus |
| **Undertold** | something moved but little/nobody covered it | surface the gap |
| **Worth investigating** | sources or data disagree | dig in |
| **Check the framing** | the same event framed in opposing ways | verify the claim |
| **Keep watching** | a change worth an eye (e.g. a reshaped record) | monitor |
| **Context** | background / self-audit / standing facts | contextualise |
| **Data integrity** | hygiene signals about the corpus itself | fix the pipeline |

The triad behind them is the engine: **convergence → overtold**, **divergence →
investigate/debunk**, **absence → undertold**.

Every Lead (the on-screen name for a briefing card) shows its **title**, a one-line
**summary**, and the **measured signal** (e.g. `growth_ratio = 4.2`, `n=6`) on its
**front**. **Click it (or press Enter) to flip it over:** the **back** carries the
**caveat**, the **method** (exactly how the figure was computed and what it does *not*
mean), why it fired, the **evidence links** back into your corpus, and an **"Open corpus
↗"** button. The caveat is in the DOM by default, on the equal back face right beside the
action — never behind a calm toggle. That is the point: **transparency is the
interface.**

> **Equal view.** In this version every source is counted once and **no source is
> de-amplified**. The source-integrity / anti-amplification layer (collapsing
> coordinated floods into single actors, novelty-weighting) is the next phase and is
> **user-guided** — the app will *propose*, you will *dispose*. Until then the
> briefing is, honestly, the raw equal-treatment view.

---

### The card → draft → newsletter loop

The payoff loop is visible from day one:

1. On any card, click **+ Add to draft**.
2. Open the **Newsletter draft** panel; add your own note to each pinned card.
3. **Export Markdown** (or **Copy**). Each claim ships **with its source links,
   method and caveat** — reproducible journalism by design.

For a *signed, tamper-evident* copy of the underlying articles, export an **evidence
bundle** from **Evidence & custody** — the receipts can ship with your issue.

---

### How the cards are produced (Briefing v0)

Each card is made by a **producer**: a function `corpus → [Card]`. Producers compose
analytics that *already return real numbers* — nothing is invented. A producer that
lacks its inputs or an optional `[analysis]` dependency **returns nothing and logs
why** (loud degradation); it never fabricates a card.

| Card | Bucket | Powered by | Status |
|---|---|---|---|
| **“X” is rising** | rising | `insights.trending` (recent vs prior-period ratio) | now |
| **Framing split** | check the framing | per-source VADER tone of a trending term | now¹ |
| **Record reshaped** | keep watching | Wikipedia large/flagged-edit detection | now |
| **Price ↔ narrative** | context | honest scipy correlation (coef + p + n) | now¹ |
| **Stale data** | data integrity | market extraction-rule `last_run_at` / `last_status` | now |
| **Diet self-audit** | context | `signals.concentration` (Gini + top-3 share over your sources) | now |
| **Echo chamber** | overtold | `signals.coordination` actor graph (near-dup + timing) | new |
| **Lonely signal** | undertold | single-source near-dup cluster that did not echo | new |
| **Capacity implausible** | investigate | articles/day vs corpus median | new |
| **Emotion profile** | context | emotion lexicon over a keyword's context windows | new² |
| **IP / legal pulse** | context | rising IP/legal terms in the news corpus | thin |
| **Ownership change** | investigate | deal-verb language (acquired/merger/divested) in recent news | thin |
| **Story lineage** | context | `signals.lineage` — a near-dup cluster ordered by publication time + wire attribution | new |
| **Coverage advisor** | context | `signals.concentration` over your sources' country/language (skew, not a cap) | new |
| **Weather check available** | investigate | `analytics.corroboration` — climate-event terms × deduced places × article dates | new |

¹ Needs the `[analysis]` extra (VADER / scipy). Without it those cards simply don't
appear — the rest of the briefing still works.
² Uses an emotion lexicon; a minimal English **sample** ships, point
`OO_EMOTION_LEXICON` at a fuller JSON lexicon for serious use (English-only).

The **echo-chamber**, **lonely-signal** and **capacity-implausible** cards come from the
source-integrity layer — see [`USER_MANUAL.md`](USER_MANUAL.md). Echo-chamber cards carry a
*Collapse to one actor* action (user-guided anti-amplification — propose → you dispose).

The **Diet self-audit** uses the first pure primitive of the shared
[`src/signals/`](../src/signals/) substrate: **concentration** (Gini coefficient +
top-N share). It is the *same maths* intended for media-ownership concentration
(FUTURE_DEVELOPMENTS §1) and people-prominence (§4) — one engine, many domains.

**Story lineage** traces an echoed story toward its **primal source**: for a near-duplicate
cluster across many outlets, it orders the pieces by publication time and detects explicit
**wire attribution** ("according to Reuters", "(AFP)") so original reporting is foregrounded
over derivative echoes. The bright line is honest: *"earliest we saw" ≠ "the truth"* — it
surfaces structure; the human judges. **Coverage advisor** surfaces geographic/linguistic
**skew in your own collection** (e.g. "~80% of what you collected is from one country") as a
gentle suggestion to broaden — it never filters or caps anything; a skewed corpus skews every
downstream signal, so seeing the skew is the point.

**Weather check available** is the first *if-this-then-suggest* card: when several of your
articles mention the same climate-event word (drought, flood, heatwave… — a curated
12-language seed list, `configs/corroboration_rules.yml`) together with the same deduced
place inside one time window, the card **offers** to fetch independent weather data for
exactly that place and window. The card itself is computed locally — it says so — and
nothing is fetched until you click **Fetch weather context**, which passes through the
same network-consent popup as every other online action. What comes back is one bounded
Open-Meteo **reanalysis** slice (CC BY 4.0, attribution shown): a *model estimate*, not a
station record — it can **corroborate or challenge** what the articles say, never prove
it. The slice is cached on disk so re-reading it later is offline; the cached state and
fetch time are always shown.

---

### Performance — precompute, cache, serve cached

The briefing **never computes per request**. The background scheduler refreshes it
after each scrape and writes a cache (`briefing_cache.json` under your data dir);
Home reads the cache and loads instantly. It is **self-updating** — it recomputes in
the background after each pass and Home re-polls on its own (a progress banner shows
while a refresh runs); there is no manual Refresh button. Dismissals
(`briefing_dismissed.json`) and the draft (`briefing_draft.json`) are small local JSON
files — single-user, local-first, never transmitted.

---

### Honesty guards (in code, not just docs)

FUTURE_DEVELOPMENTS §6 forbids a single automated trust/quality score (it bakes the
scorer's worldview into a false-objective number and *will* misclassify small, foreign,
new or dissident sources). That ban is enforced **mechanically**:

- `src/briefing/card.py:assert_no_score_fields()` rejects any `Card` field whose name
  implies a composite score (`score`, `trust_score`, `credibility`, `rating`,
  `verdict`, …). It runs at import and a test asserts it holds.
- The numeric a card carries lives in `signal` as **one measured quantity with a
  stated method** — a growth ratio, a Gini value, a correlation coefficient — never a
  blended score over incommensurable dimensions.
- **Surface, don't suppress.** Dismissal is reversible; any future down-weighting will
  be transparent, tunable, off by default, and reversible.

---

### API

All under `/api/briefing` (loopback only, like the rest of the app):

| Method & path | Purpose |
|---|---|
| `GET /api/briefing` | the cached feed, grouped by bucket (`?force=true` to recompute) |
| `POST /api/briefing/refresh` | recompute now |
| `POST /api/briefing/dismiss` · `/restore` · `/dismissed/clear` | manage dismissals |
| `GET /api/briefing/draft` | the current draft (pinned cards + notes + title) |
| `POST /api/briefing/draft/add` · `DELETE /api/briefing/draft/{id}` | pin / unpin a card |
| `PUT /api/briefing/draft/note` · `/title` · `POST /draft/clear` | edit the draft |
| `GET /api/briefing/draft/export.md` | the evidence-carrying Markdown |

---

### Roadmap (status)

Phases A–D are shipped: the card+briefing spine (A), the full `src/signals/` substrate
— concentration, near-dup/coordination, novelty (B), the source-integrity profile +
user-guided anti-amplification (C, see [`USER_MANUAL.md`](USER_MANUAL.md)), and crowdsourced
signed annotation bundles (D, see [`USER_MANUAL.md`](USER_MANUAL.md)). Phase E ships the
composable verticals as cards (emotion, IP/legal news); the **law / IP primary-source
change-tracking verticals** (ingesting `legislation.gov.uk`, EUR-Lex, patents/dockets)
remain the documented next step — they reuse the existing change-tracking and
near-dup/correlation engines but require live external sources. See
[`ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md) Phases B–E.


---

## Source integrity & anti-amplification

> **Status:** `0.06` Phase C — shipped and tested. The keystone of the intelligence
> layer (FUTURE_DEVELOPMENTS §6). Pairs with [`USER_MANUAL.md`](USER_MANUAL.md) and
> [`USER_MANUAL.md`](USER_MANUAL.md).

The other tools surface signals; **this one decides whose signal counts** — *without
becoming an arbiter of truth*. It is the answer to the "garbage in" problem.

### The surprise: treating every source equally is **not** neutral

Trending, prominence, synchrony and "what's covered" all **count outlets and volume**.
So equal-treatment-of-outlets, applied to a volume metric, has a built-in bias:
*whoever produces the most wins.* A well-resourced actor who spins up 40 outlets (or
troll farms, or content mills) converts capital directly into apparent consensus and
**dilutes** honest single-source stories into nothing. Doing nothing is not neutral —
it subsidises the flooder.

The resolution is not to *score* sources. It is to define neutrality over the right
**unit**: equal treatment of *independent actors weighted by the new information they
contribute*, not of *outlets*. **Counting sock-puppets as voices is a measurement
error, not neutrality.**

### What is measured (and what is forbidden)

We live strictly in the **allowed** half of the §6 distinction:

- **(A) Veracity / quality scoring** — "is this source truthful / good?" — is
  **forbidden to automate.** It bakes the scorer's worldview into a false-objective
  number and *will* eventually score a good-but-unusual source down too.
- **(B) Authenticity / structure signals** — "is this source what it claims to be? one
  node of a coordinated network? does it *originate* or only *echo*? is its output
  within human capacity? is it transparent about who runs it?" — these are, to a real
  degree, **measurable structural facts.** All design lives here.

#### The shared engine (`src/signals/`)

| Primitive | Measures | Powers |
|---|---|---|
| `concentration` | Gini + top-N share | ownership/diet concentration, prominence |
| `near_dup` | MinHash + LSH near-duplicate clusters | echo / syndication detection |
| `coordination` | actor graph from near-dup + lockstep timing | actor-collapse |
| `novelty` | share of word-shingles new to the corpus | originates-vs-echoes weighting |

All four are **pure** (no DB, no network), property-tested, and carry method + caveat.

#### How near-identical text is found, and how often it is wrong

Each article is cut into runs of five words. The overlap of two articles is the number of runs they
share, divided by the number of different runs in the two articles taken together. The app estimates
this overlap from 128 hash values per article, so every figure has an error. Two articles are joined
when the estimate reaches 0.5, 0.6 or 0.7, depending on the view. The error was measured on 3,000
pairs of invented 600-word texts for each line:

| True overlap | 19 estimates in 20 were within | Joined at 0.5 (%) | Joined at 0.6 (%) | Joined at 0.7 (%) |
|---|---|---|---|---|
| 0 % | 0.00 | 0 | 0 | 0 |
| 10 % | 0.05 | 0 | 0 | 0 |
| 30 % | 0.08 | 0 | 0 | 0 |
| 50 % | 0.09 | 49 | 1 | 0 |
| 70 % | 0.08 | 100 | >99 | 54 |
| 80 % | 0.07 | 100 | 100 | >99 |
| 90 % | 0.05 | 100 | 100 | 100 |
| 100 % | 0.00 | 100 | 100 | 100 |

Near the level itself the answer is close to a coin toss: a pair with a true overlap of 70 % is
joined at 0.7 about half the time. Real articles vary in length and repeat themselves, so take the
table as a guide. A few articles joined in a chain (A with B, B with C) form one group even when A
and C differ. You can repeat the measurement with `python scripts/near_dup_error_table.py`.

Small edits spread through a text lower the overlap quickly: with one word in twenty changed, about
60 % is left, so such a copy is usually not joined at 0.7. Chinese and Japanese are written without
spaces, so there a run is five stretches of text between punctuation marks, and an edited copy is
missed more often. In Hindi and Bengali words are also cut at vowel signs, so the runs are shorter.

**From 0.2.0 until this correction, the app used a method with much larger errors.** In the same
test, at 0.7, it joined 3 % of the pairs with an overlap of only 10 % and 32 % of those with 50 %,
and it missed 11 % of the pairs with 90 %. Groups found now can therefore differ from those shown
before. A collapse you applied earlier is kept and marked on the desk, and never undone for you. A
Lead pinned to the draft and a saved bulletin keep their text, with a mark beside it. A claim trail
bundle exported by an earlier version still verifies, because the file is what was signed, but the
check says that it was made with the earlier method.

### Anti-amplification is **user-guided** (propose → you dispose)

Anti-amplification is **never** a silent transform the app performs and you merely
*undo* — that would make the app the arbiter §6 forbids.

- **Default = "equal but aware."** The raw equal-treatment view is the baseline; a
  coordinated flood is **annotated on it** (the *echo-chamber* card), not collapsed.
- **You apply a collapse**, per-cluster or globally. Only then does a coordinated
  network fold into **one voice** in any count that measures consensus (how many
  independent voices carry a story).
- **Every applied collapse stays flagged and reversible.** One click expands it to its
  members; reverting reproduces the raw equal counts **exactly**. *No collapse is ever
  applied without your explicit action* — enforced by a test.

This is the **source-integrity desk** (Settings → Advanced → Safety → "Open the source-integrity
desk"): *Scan for coordination* lists proposed actors with their evidence (shared text,
lockstep timing); *Apply collapse* / *Expand (revert)* are yours to choose.
The echo-chamber Leads on Home carry the same *Collapse to one actor* action.

### The source profile — measured dimensions, **no composite score**

Per source, a panel of *measured* signals — and **deliberately no single trust
number** (the forbidden "B"). A 0–100 score is false precision over incommensurable
dimensions, Goodhart-gameable, a single point of capture, and *will* misclassify
small / foreign / new / dissident sources. The ban is enforced in code (the profile
returns `no_composite_score: true` and a test asserts no aggregate `*score*` key).

Dimensions (each with its own method + caveat):

- **Coordination** — actor membership, with whom, how many shared stories.
- **Novelty** — does this source originate or mostly echo? (relative to *your* corpus).
- **Output capacity** — articles/day vs the corpus median (a *question*, not a verdict;
  wire agencies and big newsrooms are legitimately prolific).
- **Transparency** — country, language, ownership/leaning tags (reputational,
  contestable, editable), and the operator-set `reliability_score` (not computed here).
- **Track record** — what this source has contributed to your corpus.

You weight which dimensions matter into *your* view — off by default, reversible, the
raw equal view always one click away.

### New briefing cards from this layer

- **Echo chamber** (overtold) — one story carried across N coordinated sources.
- **Lonely signal** (undertold) — a substantive single-source story that did not echo.
- **Capacity implausible** (investigate) — a source publishing far above the corpus norm.

### API

| Method & path | Purpose |
|---|---|
| `GET /api/integrity/profile?source=` | the no-composite measured-signal panel |
| `GET /api/integrity/actors` | proposed coordinated actors, each flagged applied/not |
| `GET /api/integrity/prominence` | story prominence in independent voices, raw vs collapsed |
| `POST /api/integrity/collapse/apply` · `/revert` | apply / undo a collapse (per actor) |
| `POST /api/integrity/collapse/apply_all` · `/revert_all` | collapse / reset globally |

### Honest limits (named)

- **Arms race / Goodhart** — every published signal is an optimisation target; this is
  defence-in-depth, never a claim of completeness.
- **False merges hurt the innocent** — the overlap is an estimate and a group can be
  wrong (see the error table above), so the evidence is always shown and a collapse is always reversible.
- **Capture** — we ship *mechanisms, not verdicts*; the default is the transparent
  equal view; you override everything.
- **The goal** is not "detect all garbage" (impossible, and claiming it would be the
  dishonest move) but to **strip garbage of its mechanical advantage** so the 40-agency
  play *stops paying off*.


---

## Shared source annotations — signed, portable, federated by trust

> **Status:** `0.06` Phase D — shipped and tested. The scaling answer to the source
> profile (FUTURE_DEVELOPMENTS §6). Pairs with [`USER_MANUAL.md`](USER_MANUAL.md).

The source profile lets *you* weight which dimensions matter. But **nobody can neutrally
assess thousands of sources alone** — so the weighting must be **collective**. The
honest, local-first, non-centralised way to do that is **signed, shareable annotation
bundles**.

- You publish your source annotations — coordination tags, ownership/transparency
  facts, leaning tags, corrections, notes — as a **custody-signed, verifiable, portable
  bundle** (reusing the same hybrid Ed25519 + ML-DSA signer as the chain of custody —
  *mutualisation*, not a second crypto stack).
- Other users **import** the bundles they choose to trust — an opt-in **web of trust**,
  **never** a central authority.
- Aggregation is **transparent**: you always see *who asserted what*, and **dissent is
  shown, not averaged** into a hidden number.

No server, no accounts, no global score — **federation by signed exchange.**

### What an annotation is (and is not)

An annotation is a **descriptive, contestable fact or tag** about a source. Kinds:
`ownership`, `leaning`, `coordination-tag`, `transparency-fact`, `correction`, `note`.
It is **never** a composite trust/quality score — that is forbidden, by design and in
code (an invalid kind like `trust-score` is rejected).

### Trust model — what a signature does and doesn't prove

Each bundle embeds the author's **public identity** and a signature over the canonical
manifest. Verification **pins** the embedded key, so a tamper-and-re-sign attack cannot
*impersonate* the original author — it merely produces a **different** author. A
verified bundle is therefore always truthfully attributed to whatever key signed it.
You then decide *which keys to trust*; only trusted authors' annotations are aggregated.

This is **web-of-trust, not proof of correctness**: trusting an author means "I want to
see their assertions," not "their assertions are true." Dissent between trusted authors
is surfaced for you to judge, never resolved for you.

### Using it (the source-integrity desk — Settings → Advanced → Safety)

1. **Author** annotations (target + kind + value) under *Shared annotations*.
2. **Export signed bundle** → a JSON file you can publish or share.
3. **Import bundle…** → the app **verifies the signature** before storing it (an invalid
   bundle is refused, loudly), then lists the author under *Trusted authors* with a
   trust toggle.
4. **Who said what?** → aggregate every assertion about a source from you + trusted
   authors, with attributions and dissent shown.

Untrusting an author excludes their annotations; removing one deletes them cleanly.

**From a backup this installation did not sign.** A restore adds such a backup's annotations to yours only where you have no annotations file yet, and each one it adds carries the mark *imported*. Where you already have annotations, what it would add is held: the *Shared annotations* panel names how many and asks whether to add them, marked imported, or to let them go (the backup still holds them; held ones never travel in a backup of yours). An imported annotation shows the mark in your list and in a lookup, and your exports never sign it as your own: a bundle leaves it out and says how many it left out.

### API

| Method & path | Purpose |
|---|---|
| `GET /api/annotations/mine` · `POST` · `DELETE /mine/{i}` | your authored annotations |
| `POST /api/annotations/export` | a signed, portable bundle of your annotations |
| `POST /api/annotations/import` | verify + store an imported bundle (refused if invalid) |
| `GET /api/annotations/authors` · `PUT /authors/trust` · `DELETE /authors/{id}` | the web of trust |
| `GET /api/annotations/withheld-mine` · `POST /withheld-mine` | annotations held from a backup not signed here: how many, then add them marked imported, or let them go |
| `GET /api/annotations/for?target=` | transparent aggregation — who asserted what |

### Honesty constraints

- **No averaging, no consensus number, no score.** Aggregation returns attributed
  claims and names *dissent*; it never collapses disagreement into a figure.
- **Local-first.** Everything is a file under your data dir; nothing is transmitted and
  there is no server or account.
- **Contestable by construction.** Every annotation is a tag/fact you and others can
  disagree about — visibly.


---

## Insights — keyword & entity analytics

### Intent

Turn the unified corpus from a search box into an analytical instrument. Keywords
and entities are extracted from **ingested article text**, stored with their
occurrences and context, and surfaced so an investigative journalist can ask:
*what is being talked about, where, when, by whom, and together with what?*

Everything here is a **real aggregate** over stored data with a stated method and
sample size — never a fabricated score (PRODUCT_SYNTHESIS §3.5).

### How it works

```
ingest an article ──► extract (baseline / opt-in spaCy) ──► KeywordMention rows
                          terms + entities, offsets        (count + first offset +
                                                            denormalised date/country/city)
                                                                   │
                          Insights tab / /api/insights  ◄──────────┘
                          trends · associations (PMI) · context · map
```

- **Extraction** (`src/analytics/extract.py`): topical n-gram **terms**
  (stopword-filtered) plus **entities** — people, companies/orgs, places — as
  single units. The baseline (no dependencies) detects entities as multi-word
  Title-Case sequences and assigns a `person`/`org`/`location` kind only from a
  gazetteer (otherwise the honest generic `entity`); an opt-in **spaCy** `[nlp]`
  extra adds real `PERSON`/`ORG`/`GPE` NER. Every keyword records **which extractor
  labelled it** — an entity type is a *labelled-by-X assertion*, not ground truth.
  Best for space-delimited scripts; CJK/Arabic segmentation is a known later step.
- **Storage** (`src/analytics/store.py`): one `KeywordMention` per (article,
  keyword) — occurrence count + first char offset (the context sentence is sliced
  from the stored article on read, so the DB stays lean) + denormalised
  `observed_on` / `country` / `city` from the source. Indexing runs best-effort at
  ingest (fast baseline, fail-open). Indexing is **automatic** — any backlog is cleared
  by a silent background top-up when you open Insights (the "remaining" count ticks to 0
  on its own); there is no "Index corpus" button. A full re-index of the existing corpus
  is available from **Settings → Advanced → Diagnostics** ("Re-index the whole corpus" / "Clean up
  keywords") as a pausable background job.

### Functions (Insights tab + `/api/insights`)

| View | Endpoint | What it shows |
|------|----------|---------------|
| Explore — trend | `GET /trend?term=&bucket=` | Mention volume over time (day/week/month), with the resolved keyword + kind |
| Explore — mind-map | `GET /associations?term=` | Co-occurring keywords ranked by **PMI** (pointwise mutual information) with sample sizes + a "association ≠ causation" caveat; click a node to recenter |
| Explore — context | `GET /context?term=` | Recent mention snippets sliced from article text, with article/source links + country/city/date |
| Trends | `GET /trending`, `GET /top` | Rising terms (recent-vs-prior **ratio**, a labelled measure) and top terms, filterable by window / kind / country |
| Map | `GET /map?days=&kind=` | Top keywords **per country and per city** (source-based region signal) |
| Indexing | `GET /status`, `POST /reindex?limit=` | Indexed/remaining counts; chunked corpus backfill |
| Missing countries | `GET /mention-places`, `POST /mention-places` | Shown only when an import or a re-index made by a version before 0.7.0 left keywords without the country of their source, or when a source was given its country after its articles were indexed: says which figures are affected and fills them in from what is stored (about 3 seconds per million keyword mentions measured on a fast disk; can be stopped and continued). Also offered on Home until dismissed, and when an import finishes |

`kind` filters: `term`, `entity`, `person`, `org`, `location`.

### Honesty guarantees

- Trends/top are real counts; "rising" is a defined recent-vs-prior **ratio**,
  explicitly *not* a significance test.
- Associations use **PMI** over article co-occurrence, returned with `n` and the
  caveat that small samples are noisy.
- Entity kinds carry extractor provenance; the baseline never claims a precise
  person/org/place type it cannot justify.
- Region on the map is the **source's** country/city (the reliable signal). The
  Map view now includes an **interactive equirectangular SVG** (zoom/pan, city
  labels on zoom) plotting cities by real lat/lon from a **gazetteer**: a small
  sample ships (`configs/cities.sample.yml`); the full set is generated from
  Wikidata (`scripts/build_city_gazetteer.py` → `configs/cities.yml`). A city with
  no gazetteer match keeps its keyword data but **no plotted position** (never a
  fabricated location). Country/city tables remain alongside the map.


---

## Wikipedia change-tracking

### Intent

Wikipedia is contested ground: articles are continuously edited, and in the LLM
era removing or rewriting history is easier than ever. This tool treats each
Wikipedia **language edition** as a tracked source whose *edits* are the data, so
a journalist can **detect and document** large-scale or revisionist changes —
e.g. prove that a sentence existed on a given date and was removed by a given
account.

> Editions are per-**language** (`en`, `fr`, `ar`, `ru`, `zh`, …), not
> per-country (there is no national Wikipedia); the UI maps languages to countries.

### Why this is not "regular article" ingestion

Articles change over time, so they cannot be stored as one-shot `Article` rows.
Two design choices follow:

1. **Use the MediaWiki Action API, not page scraping** — `revisions`,
   `recentchanges` (with byte deltas), and `compare` (server-computed diffs). This
   is the efficient, ToS-friendly, change-oriented path.
2. **Store deltas, not re-copies** — keep **one** compressed full-text baseline
   per page (`wiki_pages.baseline_text`); every edit after is a `wiki_revisions`
   row holding the **diff + signed byte delta + flags**, never the whole new
   article. Any historical version is reconstructable by replaying diffs.

**This answers the redundancy/disk question:** a cosmetic edit is a tiny diff
carrying MediaWiki's `minor` flag and is filtered by a size/minor threshold, so it
costs almost nothing. Storage scales with **edit activity on watched pages**, not
with the multi-GB article corpus — you never need the full dump for tracking.

### Detecting large-scale / suspicious edits (honest)

`src/wiki/flagging.py` flags an edit and records **reason codes** — it surfaces
*candidates*, it does not pronounce "disinformation":

- `large_removal` / `large_addition` — byte delta beyond a threshold
- `revert` / `blank` — MediaWiki change tags (`mw-reverted`, `mw-undo`, `mw-blank`…)
- `anon_large` — a medium+ edit from an anonymous IP
- `burst` — many edits to one page in a short window
- `ores_damaging` — optional **Wikimedia ORES** "damaging" probability, presented
  as a *labelled-by-ORES* assertion (like our entity provenance)

Minor cosmetic edits are never flagged. Each flagged edit is documented with its
diff + provenance (revid, editor, timestamp), which plugs into the existing
**chain-of-custody** for signed/timestamped evidence.

### Two clearly-separated subsystems (UX)

1. **Watch & track** (lightweight, instant, the default): a watchlist of pages /
   categories per language edition; poll revisions on the in-app scheduler; store
   revisions + diffs + flags; a diff viewer + per-page timeline. No bulk download.
2. **Offline baseline** (heavy, optional): lives in **Settings → Wikipedia
   offline baselines** (deliberately out of the way of the lightweight tracker). A
   **selectable list of language editions** (curated, largest-first, with each
   language's own name and a coarse size tier) replaces free-text code entry; the
   exact current dump size is read from the server on demand (`Estimate size`),
   then download / pause / resume / delete. The list comes from
   `GET /api/wiki/languages`; the downloader still accepts any edition code.
   (Size reality: current-text enwiki ≈ 22 GB compressed; full history is
   terabytes — only needed for offline historical diffs.)

### Status

- **Done:** schema (`wiki_pages`, `wiki_revisions`; migration `d4e5f6a7b8c9`);
  the MediaWiki API parser + live client (`mediawiki.py`, `client.py`); the
  edit-flagging logic (`flagging.py`); ORES client (`ores.py`); the tracking
  orchestrator (`track.py`, baseline + delta storage); the Wikipedia lane beside feed collection;
  the **API** (`/api/wiki/*`) and **Settings → Wikipedia** (watchlist, track now,
  flagged-changes feed, diff viewer); the **offline baseline downloader**
  (`dumps.py` — per-language, resumable, size probe) now driven by a **language
  picker** (`languages.py`, `GET /api/wiki/languages`) relocated to **Settings →
  Wikipedia offline baselines**. All pure logic + orchestration unit-tested with
  fixtures (no network).
- **Next:** cross-link wiki diffs into the Insights keyword analytics; optional
  EventStreams firehose; evidence-export of a flagged diff via chain-of-custody.

### Ethics

All fetching honours the MediaWiki API usage policy (identifying User-Agent,
`maxlag`, rate limits) — more considerate than scraping. We store only public
revision data; nothing is fetched until tracking runs.


---

## World law — change-tracking for statutes, gazettes & IP

> **Status:** `0.06` Phase E. Change tracking for a chosen set of documents is shipped;
> collecting all the laws of a country is not built yet (see below).
> Reuses the change-tracking engine (`src/wiki`) and the shared `src/signals/` engines.

Follow a chosen set of **official legal documents** — statutes, legislation, official gazettes,
IP records — and **track how each one changes over time**. Law is public in
many countries and changes by amendment, so the data *is the diff*: what changed, when.

### On by default — a worldwide catalog of real official sources

`configs/legal_sources.yml` ships a curated, worldwide set of **real official primary
sources** — national legislation databases (`legislation.gov.uk`, EUR-Lex, Légifrance,
`gesetze-im-internet.de`, `congress.gov`/`govinfo.gov`, `legislation.gov.au`,
`indiacode.nic.in`, `elaws.e-gov.go.jp`, `law.go.kr`, …), official gazettes, IP offices
(WIPO Lex, USPTO, EPO, EUIPO, JPO, …) and open case-law/filing systems (CourtListener,
SEC EDGAR). On first run these are seeded as ordinary **ingestible, searchable** sources
(`source_type` legal/ip), so they flow through the *same* ethical pipeline as news.

A curated subset of stable, well-known **consolidated-law documents** (e.g. the UK Human
Rights Act, the EU GDPR, the US Constitution) is registered for **change-tracking** out
of the box.

**States, provinces and other subdivisions.** A law can belong to a subdivision of a
country: a catalogue row may say `subdivision:` with its ISO 3166-2 code (such as
`DE-BY`), or an OpenStreetMap relation id where no code exists, and the law reader then
shows a **Subdivision** line. The law coverage report (`law-coverage.json` in the
Diagnostics file) has a subnational section for five families (US states, German Länder,
Canadian provinces, Swiss cantons and Indian states), 130 jurisdictions, each in one of four states: tracked, verified but not yet tracked, unverified, or no eligible source; the same countries' other first-level units are reported apart. On a fresh install none is tracked or
verified: the candidate sources' robots and licences have not been read yet, and a
candidate is never counted as verified. This section has no screen of its own yet.

### How tracking works (reuses the Wikipedia engine)

For each tracked document, the first successful fetch is the immutable **baseline**
("the law as it stood on date X"). Every later fetch whose *normalised visible text*
differs records a revision carrying the byte delta, a capped unified **diff** against the
baseline, and an honest **large-change flag** (reusing the wiki flagging thresholds).
Run it from the **Governments tab → Law subtab** ("Track changes now") or in the
background while collection runs (Settings → Advanced → Collection → **Re-check the laws I watch on every pass**). All fetching is through the **ethical,
robots-fail-closed** path.

### Reading a law from the publisher's own XML (structured sources)

A web page has to be *reconstructed* into text: strip the navigation, the search form,
the cookie banner, and hope what is left is the Act. That works, and it is what the
tracker does for most sources — but the stored copy of one UK Act once opened with the
portal's own search form, and everything derived from it (a "Personal Acts" person, a
"PART" organisation) came from text that was never in the Act.

Where a publisher serves its **own XML**, none of that applies: there is no page chrome
in the file, because the file is not a page. Open Omniscience can read
`legislation.gov.uk`'s CLML directly, which additionally gives two things a page cannot:

- **Provisions with citable addresses.** Each section is read with the Part/Chapter path
  above it, so a change can be reported as *"section 12 of Part 2 changed"* rather than
  as a count of bytes. Sections are matched by that address and never by position —
  otherwise inserting one section would report the whole rest of the Act as amended.
- **Dates that mean what they say.** Enactment, consolidation point, and the date *we*
  fetched it are three separate fields with no fallback between them. A date the document
  does not state is shown as unknown, never filled in from another one. (This is why a
  tracked law shows no publication date unless the document itself supplies one: the only
  date available was the day we polled the page, and a poll date is not a publication
  date.)

The per-section comparison is **additive and experimental**: the ordinary text diff still
decides whether a revision is recorded and still carries the large-change flag. And one
limit is stated rather than smoothed over — a section that is *renumbered and rewritten*
in the same amendment is reported as one removal plus one addition, because matching it to
its former self would mean guessing which of two differently-numbered sections is "the
same one, edited".

**What is not there yet:** nothing yet fetches those XML documents automatically. Reading
a jurisdiction's full legal corpus means walking the publisher's own list of it (the UK
lists every Act; France lists 76 codes), and that enumeration is not built. Until it is,
the tracked set stays the curated one, and the coverage report honestly says
"coverage unknown" rather than presenting a tracked-document count as if it were the
whole corpus.

### Checking that the law fixes reached your data

Two law fixes heal **quietly, on a document's next successful fetch**: page chrome is
re-read out of a stored baseline, and a publication date that was really a poll date is
cleared. Both are correct — and a document whose portal is unreachable never heals, which
is exactly the case worth knowing about.

The **law-ingest** report (in the all-diagnostics bundle, or on its own) answers that from
stored data with no network call: what each tracked document's last check recorded (a
count per outcome, such as unchanged, re-read, error or deferred, and each document's own
outcome and time of last attempt), and whether any law article still carries a
publication date it should not. A document whose last check failed is one worth looking
at, but the report cannot tell whether it was re-read once before it started failing:
that is not recorded. The re-read count itself only counts documents whose most recent
poll was the re-read, so on an install where every document has healed it falls back
toward zero.

It also reports **chrome residue** — navigation text still present in a stored body. Read
that as a *measurement*, not a verdict: the chrome strip deliberately removes only what
the markup declares to be chrome and leaves the rest, because a text-matching rule would
also delete an Act's own section headings. Residue after a correct re-read is expected;
the number tells you how much undeclared chrome is in your corpus, and the marker list is
a floor, so zero means "none of these", never "no chrome".

### Briefing cards from the law corpus

- **Law changed** (watch) — a flagged change to a tracked legal document.
- **Model legislation** (investigate) — near-identical legal text across two or more
  jurisdictions (the §1/§2 near-dup engine), a measurable diffusion pattern.

Plus, because legal text is in the unified corpus, **law ↔ news** correlation and
keyword analytics work over it like any other source.

### API

| Method & path | Purpose |
|---|---|
| `GET /api/law/status` | coverage: documents per jurisdiction, change/flag totals |
| `GET /api/law/documents` | tracked documents (optionally `?jurisdiction=`) |
| `GET /api/law/documents/{id}` | one document with its change history (diffs) |
| `GET /api/law/changes` | recent (flagged) legal changes, newest first |
| `POST /api/law/track` | fetch all watched documents now (ethical fetcher) |
| `POST /api/law/seed` | (re)seed the worldwide catalog + register documents |

### Honesty constraints (law is high-stakes)

- **Not legal advice, not the authoritative source.** The aggregated copy is a
  *research mirror*; every record links back to the official gazette, and the UI says so.
  Track and surface; never interpret legality or judge a law.
- **"Public" ≠ "freely redistributable."** Licences vary even where text is public —
  each is respected, attributed, with provenance stored, robots fail-closed (as for news).
- **Scope honestly.** "Every country" is the north star, not v1: the catalog is broad but
  curated, and change-tracking is by normalised-text diff (consolidated-text portals give
  the cleanest signal). Where a publisher serves structured XML, per-section diffs are
  available (see above) — CLML today; Akoma Ntoso / ELI are not yet read. The tool says
  which it has for each document, and refuses to guess: a document it cannot parse
  structurally keeps the text diff rather than being reported as if it had sections.
- **Translation** (via the local LLM) is a separate, clearly-labelled aid — never an
  authoritative legal translation.


---

## Markets: financial, stock-exchange, and commodity/rare-earth intelligence

Open Omniscience ships a **curated, worldwide catalog of market sources** so it is
ready to ingest financial-market coverage out of the box, and a **Commodities** tab that
turns *configured* pages into a real, chartable price series correlated with news.

This document explains what's pre-packaged, what isn't, and why — because the
honest boundary here matters more than a long feature list.

### What is pre-packaged (ready to run as-is)

`configs/markets_sources.yml` is seeded automatically alongside the news catalog
(`configs/sources.yml`) on first launch and via **Settings → Advanced → Sources → Seed
starter sources**. It contains ~110 curated entries identified by stable primary
domain:

- **Stock & securities exchanges** worldwide (Americas, Europe, Asia-Pacific,
  Middle East, Africa) — NYSE, Nasdaq, LSE, Euronext, Deutsche Börse, JPX, HKEX,
  SSE/SZSE, NSE/BSE India, SGX, ASX, B3, Tadawul, JSE, and many more.
- **Commodity / metals / energy / derivatives exchanges** — CME Group, ICE, LME,
  SHFE, DCE, ZCE, INE, **GFEX** (rare-earth & industrial-silicon futures), MCX,
  Eurex, MGEX.
- **Commodity & rare-earth price/data sources** — Shanghai Metals Market, Kitco,
  USGS, World Bank Pink Sheet, EIA, IEA, OPEC, Fastmarkets, Argus, Benchmark
  Mineral Intelligence, S&P Global Commodity Insights.
- **Financial news & data publishers** — Bloomberg, Reuters, FT, WSJ, CNBC,
  MarketWatch, Nikkei Asia, Caixin, and others.

These are ordinary **sources**: they feed the unified corpus through the same
ethical fetcher (robots.txt fail-closed, rate-limited). Each carries a
`source_type` (`stock_exchange` / `commodity` / `financial`), region, country and
tags, so you can filter them in **Settings → Advanced → Sources** and attach price rules in
**Commodities**.

> RSS feeds are intentionally left blank for these entries (a wrong feed URL is
> just noise). Ingest them with the recursive crawler, or add a verified RSS feed
> per source from **Settings → Advanced → Sources**.

### Getting real price numbers

A price series is only produced where you tell the app **exactly where the number
is** — there is no magic page-reading, by design. Two honest paths:

#### 1. Per-page extraction rules (Commodities tab → "Configure data sources")

*(The feeds and extraction rules live in a collapsed "Configure data sources" section on
the Commodities tab; the curated feeds themselves refresh automatically in the
background.)*

Add a rule (source, symbol, page URL, **CSS selector**, optional attribute /
value-regex, currency, unit), then press **Test**. Test fetches the page once and
shows the *exact* value found — or the *exact* reason it didn't match — so you can
tune the selector with real feedback. Matching rules store one `CommodityPrice`
per day, which the inline charts and price↔news correlation read.

Templates to copy: `configs/market_rules.example.yml`.

**Caveat (read this):** most exchange/quote pages render prices with JavaScript,
so the number is *not* in the static HTML the fetcher receives and a selector will
find nothing. This is why working selectors are **not** pre-shipped — guessing
them would mean fabricated numbers. Server-rendered pages (many official/statistical
sites, some data tables) work well; heavily client-rendered quote widgets do not.

#### 2. Official CSV feeds (recommended — reliable, ships with a catalog)

For trustworthy numeric history, import a machine-readable CSV series from an
official source. This is the reliable path and the app ships a starter catalog
(`configs/commodity_feeds.yml`) you can import in one click from
**Commodities → Configure data sources → Official price feeds**, or via the API:

```
GET  /api/markets/feeds                # list curated feeds + how many points each has
POST /api/markets/feeds/{key}/import   # import one (e.g. copper, wti_crude, brent_crude)
POST /api/markets/feeds/import-url      # import ANY CSV URL you supply (user-customizable)
```

**Primary provider — FRED** (Federal Reserve Bank of St. Louis): a stable,
no-API-key CSV endpoint, `https://fred.stlouisfed.org/graph/fredgraph.csv?id=<ID>`,
which **redistributes the World Bank "Pink Sheet" commodity series** (the
"Global price of …" IDs — copper `PCOPPUSDM`, brent `POILBREUSDM`, etc.) and
**EIA** energy series (`DCOILWTICO`, `DHHNGSP`, …). First column is the date,
second the value; missing values (`.`) are skipped, never stored as zero. Import
is idempotent per `(symbol, market, date)`.

**Comparable sources** you can add as a custom feed (URL + optional column names):
- **World Bank** Commodity Markets ("Pink Sheet"): the `.xlsx` is at
  <https://www.worldbank.org/en/research/commodity-markets>; the same series in
  clean CSV come via the FRED feeds above.
- **U.S. EIA** energy open data: <https://www.eia.gov/opendata/>
- **IMF** Primary Commodity Prices: <https://www.imf.org/en/Research/commodity-prices>
- **USGS** mineral commodity data (rare earths): <https://www.usgs.gov/centers/national-minerals-information-center>

The default column mapping is column 1 = date, column 2 = value (the FRED
convention); name `date_column` / `value_column` explicitly for other layouts.

There is also a direct file-upload path for a CSV you already have:

```
POST /api/commodities/{symbol}/prices/import-csv      (multipart file upload)
```

> If a provider renames or retires a series, the import fails **loudly** (HTTP
> error / no usable rows) rather than inventing data — fix the URL in
> `configs/commodity_feeds.yml` or use a custom feed.

### Why no auto-extracted prices on day one?

Because a number with no verifiable origin is worse than no number. Everything in
this tool is built so that a figure shown to the user came from a real
measurement: a selector that actually matched, or a CSV that was actually
imported. The catalog gets you the *sources* instantly; you decide, per page, when
a price is trustworthy enough to record.


---

## Chain of Custody

Open Omniscience makes a deliberately *narrow and honest* evidentiary claim:

> **This corpus contained _this_ item, with _this_ content, recorded at _this_
> time, and the record has not been altered since — and here is cryptographic
> proof you can check yourself, offline, without trusting this tool.**

That is genuinely useful for an investigative journalist: it defends against
"you fabricated this," "you back‑dated this," or "you quietly edited it after the
fact," and it lets you show you reported something *before* a source page was
changed or deleted. It is **not** a whistleblower submission system (like
SecureDrop), and a "source" in this tool is a *news outlet*, not a confidential
human source. Keep that scope in mind when reasoning about protection.

This document describes the real mechanisms (`src/custody/`, `src/reporting/`) and
is explicit about what each one does and does **not** prove.

---

### The three properties, and how we get each one honestly

| Property | Mechanism | What it proves | What it does **not** prove |
|---|---|---|---|
| **Integrity** | Ed25519 (+ optional ML‑DSA) signatures over a canonical serialization; Merkle root over all provenance fields | The bytes have not changed since signing; everything is covered, not just the content | — |
| **Provenance** | **Pinning** the signer's known public key | The record was signed by *that* signer | Anything, if you don't pin a key — a valid signature alone only means "signed by the key embedded in the bundle" |
| **Time** | `local` (self‑asserted) **or** OpenTimestamps (Bitcoin‑anchored) | Local: a time the tool asserts. OTS: the content existed *no later than* a Bitcoin block | Local time proves nothing to a third party; OTS proves a *ceiling* on time, not the exact moment |

We refuse to fake any of these. If a real third‑party timestamp can't be obtained
(offline, or the library isn't installed) the code raises rather than inventing a
time — the failure mode the project's charter forbids (PRODUCT_SYNTHESIS §3.7).

---

### Components

#### 1. Signed evidence bundles — `src/reporting/evidence.py`
A point‑in‑time export of selected articles, each with its provenance and a content
hash, bound by a **domain‑separated Merkle root** and an **Ed25519 signature**.
Verify offline with `scripts/verify_evidence.py <bundle.json> [signer_pubkey]`.
Exposed at `POST /api/reports/evidence` and `/api/reports/evidence/verify`.

A bundle made from a search holds **every** article the search matched, never only the most relevant ones: the manifest records the query, the exact number of matches and that the set is complete, and verification checks that number against the items. A search that matches more than 100,000 articles (`OO_EVIDENCE_MAX_ARTICLES`) is refused before anything is written, with the exact count, so you can narrow it; the methods appendix follows the same rule and always prints the exact count. Before 0.7, a bundle made from a search with more than 20,000 matches held only the best 20,000 and did not say so: re-make such a bundle. The same holds for a methods appendix made then. Verification checks that a bundle agrees with itself (the signer's statement against the items it holds); it cannot tell whether a bundle made before 0.7, which has no such record, was cut. The limit is read when the app starts. Reading the library for one such file is limited to 600 seconds (`OO_EVIDENCE_READ_LIMIT_S`, from 10 to 3600): raise it when a large selection on a slow disk is refused for taking too long.

The signing key lives in `keys/evidence_ed25519.pem` under your data folder. On an encrypted
store it is wrapped under your passphrase (a key made before is wrapped, unchanged, the first time
an export loads it with the store unlocked), so a copy of the data folder alone cannot sign as
you; with no passphrase it stays `0600` in the clear. If a restored backup brought a key wrapped
under another install's passphrase, an evidence export and every backup (a backup signs its manifest
with this key) say they cannot open it and replace nothing: use the passphrase it was wrapped under,
or move the file aside to have a new key made (bundles signed with the old key still verify against
its public key). A lost passphrase loses the key; there is no recovery.

#### 2. Hybrid signatures — `src/custody/signing.py`
Combines **Ed25519** (fast, classical) with **ML‑DSA** (FIPS 204, post‑quantum,
the standardised successor to CRYSTALS‑Dilithium). Two rules make this honest:

- **Honest labels.** A signature is labelled `hybrid` only when an ML‑DSA key was
  actually used. Without the `pqc` extra installed, signing produces an `ed25519`
  signature and says so — it never claims quantum resistance it didn't produce.
- **Hybrid means AND.** A `hybrid` signature verifies only if **both** components
  verify. A verifier that lacks the post‑quantum library cannot check the ML‑DSA
  half and therefore **fails loudly** — it never silently passes on the classical
  half alone. (A scheme that accepts *either* signature is worthless once the
  classical one is broken.)

Private keys are encrypted at rest with AES‑256‑GCM under a scrypt‑derived key
when the app holds a passphrase (`OO_KEY_PASSPHRASE`, or else the database
passphrase); otherwise they are written `0600` in the clear and the protection
level is reported truthfully as `plaintext-0600`.

#### 3. Custody log — `src/custody/log.py`
An **append‑only** SQLite ledger. Each action (`ingest`, `access`, `export`,
`redact`, …) becomes an entry that is **hash‑chained** to its predecessor,
**signed**, and **timestamped**. `verify()` re‑checks sequence order, chain links,
per‑entry hashes, signatures, and timestamp digests. Exports verify offline:

```bash
python scripts/verify_custody.py custody_bundle.json [--pin] [--accept-unendorsed-rotation]
```

REST: `POST /api/custody/log`, `GET /api/custody/{item}`, `.../verify`,
`POST /api/custody/export`, `POST /api/custody/verify`.

Opt‑in auto‑logging on ingest: set `OO_CUSTODY_ON_INGEST=1`
(`Config.custody_on_ingest`). It is **off by default** — an explicit evidentiary
choice with a small per‑article signing cost, not silent always‑on behaviour.
It is fail‑open: a custody error never breaks ingestion.

#### 4. Anchoring — `src/custody/anchor.py`
Publishes a Merkle root to an external witness so its existence time doesn't rest
on your own clock or key:

- **`local`** (default, offline): records the root in a local anchor book. Proves
  only that *this tool* stored it — internal audit, not third‑party proof.
- **`opentimestamps`** (network): anchors an opaque hash into Bitcoin. No wallet,
  no fee, independently verifiable. Falls back to an explicit *unavailable* error
  when offline — never a fake receipt.
- **`ethereum` / `ipfs` / `arweave`**: declared but **not implemented**. They
  refuse with a clear error rather than shipping as stubs whose `verify()` always
  returns false.

REST: `POST /api/custody/anchor`, `GET /api/custody/providers`.

#### 5. Settings — `src/custody/settings.py` (GUI‑configurable)
Custody behaviour is operator‑controlled at runtime, not just via env/YAML.
Preferences persist to `custody_settings.json` under the data dir and are edited
from the **Chain of custody** panel in the web UI (or the REST API):

- **`pqc_enabled`** — request hybrid Ed25519 + ML‑DSA signing.
- **`anchoring_mode`** — `local` (default) or `opentimestamps`.
- **`auto_log_on_ingest`** — append a signed entry on every successful ingest
  (defaults to the legacy `OO_CUSTODY_ON_INGEST` flag until a preference is saved).
- **`default_actor`** — optional actor label for auto‑logged entries.

**Honesty invariant.** A toggle is a *request*, not a guarantee. The API and GUI
always surface the **effective** state (preference **AND** library availability):
if PQC is enabled but `pqcrypto` is not installed, the signer stays Ed25519‑only
and the UI says so — it never shows a green "hybrid" light it cannot back up. Same
for OpenTimestamps without the `timestamping` extra.

REST: `GET /api/custody/settings`, `PUT /api/custody/settings`.

A typical "maximum proof" workflow:

```
export evidence bundle  ->  take its merkle_root  ->  POST /api/custody/anchor
  (POST /api/reports/evidence)                         {merkle_root, "opentimestamps"}
```

---

### ⚠️ Privacy: anchoring can deanonymise you

Anchoring to a **public** blockchain is **permanent publication** of a hash and a
timestamp. The hash itself reveals nothing about the content, but the *act* of
submitting reveals your IP and timing to the calendar/RPC operators, and a funded
on‑chain wallet creates a money trail. For anyone who needs anonymity:

- Prefer **local + OpenTimestamps** over public‑chain wallets.
- Route OpenTimestamps submissions through **Tor** (e.g. `HTTPS_PROXY`).
- Or skip external anchoring entirely and rely on local timestamps + signing.

Confidentiality and public‑chain anchoring are in tension. The default
configuration (offline local provider, self‑asserted local time) leaks nothing.

---

### What we deliberately did **not** build

- **No fake RFC‑3161 TSA.** Returning `datetime.now()` and calling it a "trusted
  timestamp" is theatre. Use OpenTimestamps (real) or local (honestly labelled).
- **No OR‑semantics hybrid signatures.** See "Hybrid means AND" above.
- **No always‑on background integrity daemon, no unencrypted key store advertised
  as "encrypted."** Keys say how they're protected; verification is on demand.

### Threat model in one paragraph

The tool runs as a **single local user, loopback‑only, on Qubes** (see
`docs/SECURITY.md`). The custody system defends the *integrity and provenance of
your own evidence trail* against later tampering and against "you made this up"
challenges. It does not, and cannot, protect a human source's identity by itself,
and naive public‑chain anchoring can actively *harm* anonymity — so anchoring is
opt‑in, defaults to offline, and ships with the warning above.


---

# What shipped in 0.0.8 — the roadmap cycle

> **Historical snapshot, see CLAUDE.md.** This is a point-in-time record of the 0.0.8 cycle;
> it is not maintained against later releases. `docs/ledger/OPEN_QUEUE.md` + `docs/ledger/`
> are the live sources of truth for what has shipped since.

Everything below is available now, entirely from the browser UI. Each feature states its
honest limit where it appears.

## Investigation recipes (Home) and the `/investigate` dashboard

The Home briefing now watches your own corpus for **space-time signals** and raises cards —
all computed locally, never from the network:

- **Promises due** — an article mentioned a date that was *in the future* when it was
  published; that date has now arrived. Time to ask what actually happened.
- **Edit-war burst** — a Wikipedia page you track is being edited at ≥3× its own recent
  weekly rate; its public record is in motion.
- **Region gone quiet** — a country that reliably produced articles for you (almost)
  stopped. The caveat is built in: this measures *your corpus*, not the region — a dead
  feed looks identical to real silence, so check the sources first.
- **Source candidates await review** — see *Discovery candidates* below.

Cards with an **"Open investigation ↗"** button open a dedicated dashboard **in a new
browser tab** (the main app keeps working; open several at once). The dashboard
auto-assembles the related panels — the original article with its provenance snippets, a
pre-filled follow-up search, the stored revision list, coverage context — carries the
card's caveat verbatim at the top, and ends with a **"Go deeper"** strip where every
suggestion is a normal action with its parameters shown. The page's whole state lives in
its URL: bookmark it, reopen it, share it between your own machines.

Switch individual recipes off under **Settings → Cards**, where they now sit beside every
other Lead this app can raise, grouped by family — the same switch, applied to all of them.

## Methods appendix

The **Methods appendix** button (on the search page and in the analysis window's action
row) downloads a Markdown document recording *how* your current selection was produced:
the app version, the verbatim Boolean query, result counts, corpus context, and one
provenance row per article (title · source · published · URL · content SHA-256). It
records selection only and asserts no conclusion — the analytical claims stay yours,
checkable against the rows. Built for fact-check verdicts and peer review; pair it with a
signed evidence bundle (Evidence & custody) when you need document + proof together.

## Synthesize results

**Synthesize results** (on the search page and in the analysis window) opens a window in
two steps: it fetches a candidate pool, shows you the matched articles with their metadata,
and lets you **pick up to 20 members** (the first ≤20 are pre-checked); it then runs ONE
local-model pass across exactly those and returns shared facts, points of disagreement and
open questions, citing member articles by number. The result carries the full synthesized
corpus with each article's metadata and reader links, and **export** options (Copy, .md, or
open as a standalone page). The synthesis is stored with model + prompt-version provenance
per member article, and the caveat travels with it: this is reading assistance over the
listed members only — never a verdict. Requires Ollama, like the other LLM features;
without it you get an honest "not reachable" message.

## Versioned exports and the citation graph

- Machine-readable exports now carry a stable contract (`oo-export-1`): JSON exports are
  self-describing envelopes (schema, app version, generated-at, the exact query, count);
  CSV columns keep their order, with the same provenance as `X-OO-*` HTTP headers. New columns
  are only appended. **Fetched From Host** (`fetched_host` in JSON) is the host the page was
  actually fetched from after its redirects; it is empty for an article stored before it was
  recorded. **Feed Entry Date** follows it. The last two, **Cap Applied** and **Matches Total**,
  say on every row whether the search reached its cap (the file holds only its most relevant
  candidates; filters may still have left every match among them), or a chosen set of more than
  1,000 ids was cut to its first 1,000 (an id past them that repeats one already in does not count),
  and how many articles matched in all
  (a repeated id counts once; empty when that count could not be made, when a chosen set was cut,
  or when library parts were not read: "false" with an empty total means the file may still miss
  articles kept in a part). In either capped case the file is named `articles-capped.csv`.
- The **citation graph** — which external domains your stored articles cite, counts only,
  no inferred credibility — exports as GraphML (`/api/links/export.graphml`) for
  Gephi/yEd/NetworkX, or JSON.

## Scheduler run log and the drop-folder export (Collect)

Every scheduler run — success or failure — appends one line to a local, auditable run log
(`scheduler_runs.jsonl`), so the corpus can answer "what ran while I was away?". Optionally,
set a **Drop-folder export** path in the Collect scheduler card: each run then writes the
new-articles delta as an envelope-JSON file into that local folder for your own pipeline to
watch. Blank = off (the default); nothing new = no file.

## Discovery candidates (Sources)

The app now suggests sources on its own — **offline only**: domains your stored articles
repeatedly cite, and packaged-catalog outlets for countries your corpus covers thinly.
Suggestions are staged, never acted on: each carries its evidence in the **Discovery
candidates** panel (Settings → Advanced → Sources), runs are capped by the scheduler's discovery budget and
recorded in the run log, and a Home card tells you when candidates await review.
**Promote** creates a *disabled* source you still have to enable; **Dismiss** is remembered
and never re-suggested. The DuckDuckGo-powered topic search remains separate, **off by
default**, and gated behind Settings → Advanced → Safety (see below).

## External topic discovery is opt-in (Settings → Advanced → Safety)

*Discover by topic* is the one feature that **sends a free-text search query to a search
engine**: it sends your topic query to DuckDuckGo, then visits each site the search returns (its
robots.txt, the result page, the feed links it names and common feed addresses such as `/rss` and
`/feed`, plus any site one of these addresses redirects to) to look for a feed, so each of those sites sees the visit too. (Other online actions — collection,
market/stats fetches, Ollama pulls, OpenTimestamps — are each consented and named too;
this is the one that transmits a query you typed.) It is **disabled by default** and
refuses with an honest
message until you enable **Settings → Advanced → Safety → External topic discovery** ("Your query
leaves this machine"). Discovering RSS feeds for sources you added yourself stays on the
local ethical-fetch path and is not affected.

## Languages

The interface now ships **complete translations in 12 languages** (English, العربية, বাংলা,
Deutsch, Español, Français, हिन्दी, Bahasa Indonesia, 日本語, Português, Русский, 中文),
including right-to-left layout for Arabic. Pick yours from the language selector; the
translations are machine-generated first drafts — corrections are welcome contributions
(see `docs/ARCHITECTURE.md` → Internationalisation).
