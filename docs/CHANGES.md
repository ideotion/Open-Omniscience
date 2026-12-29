# Changelog

> The repository’s **default branch is `main`** (permanently, since 2026-07-15 — the branch name and the version number are independent). Historically each cycle branch `0.0N` produced release `0.0.N`, the consolidated `0.09` cycle produced **`0.1.0`, the first alpha**, and since then each `0.N` cycle has closed with **`v0.N.0`** — the `0.2` cycle produced **`0.2.0`, data safety at scale** (tagged `v0.2.0` after the live-corpus P0 validation), the `0.3` cycle produced **`0.3.0`, measured & verified** (tagged `v0.3.0`), the `0.4` cycle produced **`0.4.0`, living sources** (tagged `v0.4.0`), the `0.5` cycle produced **`0.5.0`, the investigator's desk** (tagged `v0.5.0`), the `0.6` cycle produced **`0.6.0`, elections and climate, plus breadth** (its `v0.6.0` tag commit is `a5dd03dd1`, on its release line), and the `0.7` cycle produces **`0.7.0`, medical papers, subnational law and the widening** (see the README’s version note and CONTRIBUTING’s cycle↔version table).

## 0.7.2 — live figures, a steadier terminal view, the links of an article, and plain words about erasing and backups (version set 2026-12-27)

0.7.2 is a fix release on top of 0.7.1. It asks for no re-analysis. It shows live figures and real import progress,
keeps the view in the launcher's window steady and lets it act on a job, keeps the links of a new article that earlier
versions missed, makes backups of Ollama models whole again with recent versions of Ollama, and says what a panic
erase can leave on the disk and what a backup does not hold.

**How to get it.** From 0.7.1, the update inside the app installs this version (Settings, Advanced, Updates), if you
installed the app the usual way and changed nothing in its folder (for git: on `main`, no local changes). It needs the
internet, and does not run in airplane mode or protected mode. From 0.6.0 and 0.7.0 it does not work, because a
dependency range changed in 0.7.1 (row 1588): if you press Update there, the app stops, installs nothing and starts
your version again. 0.5.0 and older have no update inside the app. In all these cases do this instead; it also works
from 0.7.1. Close the app, open a terminal in the app's folder and run these lines one by one:

```
git fetch origin tag v0.7.2
git merge --ff-only v0.7.2
./install.sh
```

On Windows the last line is `powershell -ExecutionPolicy Bypass -File install.ps1`.

If the second line says that it cannot go on, it has changed nothing: stop there and do not run the installer. The
first line can download about 200 MB, from the oldest versions about 300 MB. Do not use `git pull`, even where the
app's own message names it: it can give you unfinished work for the next version. Both ways connect to GitHub, which
then sees your address, and these commands do not follow the app's airplane mode or protected mode; the installer also
fetches packages from the internet.

**What this release does not claim.** Rows A to C of [the 0.7 gate](product/RELEASE_0.7_GATE.md) are still open on the
same operator steps as in 0.7.0. The translated text is written by AI and says so.
**The two per-release checks:** they ran on this release's code (`10abe7c3c`, 2026-12-29), in a sandbox. The
no-telemetry claim was re-checked: the socket-importer ratchet, the airplane socket guard and the guard against
private addresses pass (101 tests); no entry joined the ratchet's allowlist since 0.7.1, and the app reaches no new
host. The encrypted click-through walked two seeded encrypted states in through the real unlock screen, each measured
encrypted at rest before and after; 173 of 176 coverage rows verified and 3 blocked, the same three as in 0.7.1, none
of them a failure. The list of merged changes that GitHub adds under this release repeats those of 0.7.1 (R1257).

The per-item lines: `python scripts/release_lines.py 0.7.2`.

### Known in this release

What 0.7.1 lists as known still applies where this section does not say otherwise, also where it says "to 0.7.1". In
particular, the setting `OO_NO_SCHEDULER=1` still starts the app online (row 1578).

- **Two programs on one library** (row 1678): Before you import a backup, repair the library or encrypt it, close
  every other Open Omniscience and every database program that uses the same data folder. If one of them opens the
  library at the moment the new file takes its place, the library can become unreadable (the copy made before it stays
  whole), and what a second running app saves afterwards is lost. This version and earlier ones. A fix is being built.
- **Two programs on one library, in earlier versions** (row 1721): In 0.6.0 to 0.7.1 on Linux and macOS, opening the
  Import page or making the diagnostics archive while a second program used the same library could let that program
  delete the library's log, or save in the middle of one of the app's own saves. What the app had just saved could
  then be lost. One running app alone is not concerned. Fixed in 0.7.2. In 0.2.0 to 0.5.0 ordinary use of the app
  could do the same; most of that was fixed in 0.6.0.
- **A model, dump or map file that is also the library** (row 1742): In 0.2.0 to 0.7.1 on Linux and macOS, if a model
  file, a Wikipedia dump or a map was also a second name (a hard link) of the app's library, which only happens when
  someone makes one by hand, a backup that includes it (for Hugging Face models from 0.3.0) read it in a way that
  dropped the app's own locks on the library. For an Ollama model file, just showing the list of models could do the
  same. A second program that used the same library at that moment could then act as if the app were not using it, and
  what the app had just saved could be lost. The app never makes such a hard link, and one running app alone is not
  concerned. 0.7.2 no longer does either, except in the rare cases that `docs/SECURITY.md` names.
- **What you save while an import runs** (row 1805): What you save in the app while a backup import runs can be gone
  after it, although the app said it was saved: saved searches and alerts, changes to sources, tags, groups, your own
  AI prompts, price rules, laws and Wikipedia pages you follow, AI answers. This can happen from the import's first
  minute on. Make such changes after the whole import has ended. Excluded keywords are kept, and an import that stops
  or fails before it has brought in any backup loses nothing you saved. Affected: 0.2.0 to 0.7.2. To be fixed in 0.8.
- **The same backup ticked twice, in earlier versions** (row 1822): If the same backup was ticked twice in one import
  (a folder and a copy of it) and the copy came last, that backup and the one just before it (more, if you raised the
  number of backups saved together in Settings) could be thrown away at the end and read "discarded"; in 0.4.0 and
  0.5.0 the second copy read "done" although nothing of it came in. Your library stayed as it was and the backups
  themselves are untouched, but importing the same list again ended the same way. In those versions, tick each backup
  once. If this happened to you, import the backups again, each ticked once. Affected: 0.4.0 to 0.7.1. Fixed in 0.7.2.
- **Alerts and saved searches from a backup** (row 1831): An alert or saved search limited to chosen outlets, brought
  in with a backup, can look at other outlets than the ones you chose, or at none, and then never alert you: the
  outlets are remembered by a number that means something else in another library. Nothing says so. After you import a
  backup made on another computer or in another library, go to Insights, Watches and press "Open" on each alert and
  saved search: its filters show the outlets it now uses. If they are not yours, or nothing comes up, choose the right
  outlets and press "Save this search". That makes a saved search, which never alerts: for an alert, press "Edit" on
  the new one and enter the smallest number of articles and the days again. Then switch the old alert off with
  "Disable" (deleting it also deletes its past matches). In the same way, the articles that open from an imported
  alert's past matches can be other articles; the dates and counts shown there are right. Affected: 0.5.0 to 0.7.2
  (past matches: from 0.3.0). To be fixed in 0.8 for imports made from then on.
- **An import ended at the wrong moment** (row 1733): If the app is ended in the moment an import puts the new library
  in place, the backup's Wikipedia, law and map content and its large files may be missing, and a later import of the
  same backup says there is nothing to do. Keep that backup: version 0.8 recognises most such imports and brings in
  the rest when it is imported again.
- **Large files an import could not restore** (row 1687): The import history and the "Last import" line do not mention
  them; the import window says it when the import ends. To be fixed in 0.8.
- **What a backup leaves out** (rows 1751 and 1756): A backup made with the app leaves out eight things you may want
  to keep: your excluded keywords, newsletter draft, dismissed cards and the local anchor book of the custody log
  (0.2.0 to 0.7.2), bulletin editions and import reports (0.3.0 to 0.7.2), keyword rings loaded or changed on this
  computer and custody entries still waiting to be written to the log (0.4.0 to 0.7.2). They stay in the data folder.
  You lose them if you uninstall with your data wiped, or move to another computer with only the backup. To keep them,
  close the app and copy these from the data folder: `bulletin/editions`, `import_reports`,
  `rings/keyword_rings_local.yml`, `keyword_filter.json`, `briefing_draft.json`, `briefing_dismissed.json`,
  `briefing_dismiss_reasons.json`, `anchors.db`, `custody_pending.jsonl`, `custody_pending.unreadable`. Treat the
  copies as not encrypted: only the anchor book can be, and in a library encrypted before 0.7.1 it may not be. From
  this version the app itself says so, on the backup page and before an uninstall that wipes your data. Before you put
  these files into another install, read "What a backup does not hold" in the user manual: they can replace files that
  are already there, and the two `custody_pending` files belong only to the library they come from.
- **AI models behind links** (row 1742): A backup leaves out models behind links that lead out of Ollama's model
  folder or the Hugging Face folder, links that lead to nothing, and model files that cannot be opened. It is then
  shown as incomplete, with their names and what to do. To back such models up now, keep the real files together in
  one models folder instead of linking single models. If that folder is not in the usual place, name it in
  `OLLAMA_MODELS` (for the app and for Ollama alike) or, for Hugging Face models, in `HF_HUB_CACHE`, or make the whole
  usual folder a link to it: `models/ollama` and `models/huggingface/hub` in the app's data folder, or
  `~/.ollama/models` when the app's own folder holds no Ollama model. Close the app and Ollama first. If the usual
  folder already exists, move what it holds to the new place before you put the link there; do not delete it. To be
  changed in 0.8.
- **Backups of Ollama models made by 0.2.0 to 0.7.1** (PR #2824): If a recent Ollama downloaded or updated your models
  (seen with Ollama 0.40.26), such a backup can be without them, and nothing said so. Make the backup of your models
  again with this version. In a backup copied as plain files, each model it holds has an entry under
  `models/manifests` or, made by this version, `models/manifests-v2`. From 0.3.0, "Move them into the app folder" left
  such models behind, and its second step could also remove files that one of them shares with a model it did move;
  that model then has to be downloaded again. Your articles and other data are not concerned.
- **Links of articles already stored** (row 1696): Every earlier version missed many links when it stored an article,
  often more than half of a page's links to other sites, more on some sites than on others. Those articles cannot be
  corrected without fetching their pages again, because the pages are not kept. Do not compare sites by these counts.
- **Agenda dates with titles in other scripts** (row 1820): Calendar dates whose titles have no Latin letters (Arabic,
  Russian, Chinese, Hindi, Japanese and others) are taken for one date when they fall on the same day: only the first
  of them is stored and shown. Affected: 0.2.0 to 0.7.2. To be fixed in 0.8.
- **Newsletters: the date** (row 1745): An imported newsletter is dated by its sender's clock, not in UTC like every
  other article: its time can be up to 14 hours off, and its day the day before or after. To be fixed in 0.8 for
  newsletters imported from then on; those already in the library keep their date, because the time zone was not
  stored. Affected: 0.2.0 to 0.7.2.
- **Newsletters: one file can stop the import** (row 1745): One newsletter whose Date or Received line holds an
  accented letter in raw form stops the whole import with the message "'Header' object has no attribute 'split'" (or
  one about a string or bytes-like object). Take that file out of the folder and import again. The message does not
  name the file: import the newsletters in smaller groups to find it. To be fixed in 0.8. Affected: 0.2.0 to 0.7.2.
- **Prices below zero** (row 1730): A price below zero can be stored as a price above zero when its source does not
  write it as a plain "-5": with a typographic minus (−5), with the minus before the currency (-$5) or after the
  number (5-), or in brackets (5). A value written ".5" is stored as 5. This concerns price feeds and prices read from
  a web page by a rule, not price files you import yourself (there such a value is left out and said). You would see
  it on the Markets page, in the price curves of the analysis window and in "Correlate with news": a price that never
  goes below zero although its source shows negative ones. Compare such a series with its source before you quote it.
  Affected: 0.2.0 to 0.7.2. To be fixed in 0.8 for new prices; prices already stored stay as they are.
- **Counts on some Home cards** (rows 1688 to 1690): Some Home cards give a wrong or incomplete article count when
  there are many articles. Story propagation, on its card and in the Patterns list, states at most 400 articles for a
  topic. The reading-diet and the unusually-fast-source cards open at most 2,000 of the articles they count, without
  saying so. The card about a topic that a source covers little shows the source's own number of articles as its "n",
  but opens all the articles on that topic. "This day in past years" states at most 40 articles, and the card about
  possible ownership changes at most 4. The articles themselves are not affected. To be fixed in 0.8.
- **A Wikipedia change without a recorded size** (row 1764): If one of the five newest flagged changes of the
  Wikipedia pages in your library was stored without its size, all "Record reshaped" cards are missing from Home until
  five newer flagged changes with a size are stored. The changes themselves are kept. Affected: 0.2.0 to 0.7.2. To be
  fixed in 0.8.
- **The fast figures store on some virtual machines** (row 1672): On a Linux virtual machine that hides the processor
  features AVX2, BMI1 or BMI2, this store is off when the installer could not download the version that fits (an
  offline install), or when the features were hidden after the install. Run `./install.sh` online to get it back; the
  log says so.

### Fixed and improved

**Task manager and terminal view**

- "Live statistics", folded behind a click, shows for collection, analysis, downloads, an import and this computer the
  last 60 seconds, the average, the highest value and the total since the start. What cannot be measured says "not
  measured" and why (PR #2822). It also shows the local AI in detail: tokens per second, where the time of an answer
  goes, what is left to do, failures and their last reason, the model, and the load of the graphics card. With vLLM
  several of these say "not measured". A table shows the totals by day for the last 90 days: numbers only, in a small
  file on your computer that is not encrypted, is in no backup and is erased with the app's data (PR #2829).
- The view in the launcher's window no longer flickers (a fault of 0.6.0 to 0.7.1), is there also after an install or
  an update with the `curl` command, and lists the jobs as the browser's task manager does. The app's lines about
  answered requests are kept in memory and shown on a key press. After an update made from Settings on Linux and macOS
  the window comes back with the new version, but only from the next update on: this one is still made by the older
  version, and the app comes back without its window. Open it from its icon to get a view that only watches (closing
  it leaves the app running), or press the power button at the top of the page ("Shut down the app") and start it
  again (PR #2819).
- It can act on a job you choose: pause, resume, cancel, stop, move a waiting download, and switch the collection
  speed. Cancel, Stop and Stop app are confirmed by typing y. Holding down the s key can no longer stop the app, and
  the window is put back as it was when the view ends (both faults: 0.6.0 to 0.7.1) (PR #2825).
- On Windows the app's process ends when you close the app, also after a stopped re-analysis (row 1651).

**Articles**

- New articles keep the links of the page that count as links to another site, each address once and at most 300 for
  an article; what counts is unchanged. On 181 saved pages, two of every three had been missed. Where the app shows
  figures built on links, it says how many of the articles were stored before this version (row 1696).

**Local AI (Ollama)**

- Models that recent versions of Ollama record in the folder `manifests-v2` are counted, moved, backed up, restored
  and erased like the others, and the export says how many models it leaves out (PR #2824).
- On Linux, restoring Ollama models beside a service whose folder the app may not write to no longer stops the
  restore; the models go to the app's own model folder, and the result says so (a fault of 0.2.0 to 0.7.1; row 1668).
- Installing Ollama from Settings names a missing program and the command that installs it, and keeps what it says on
  the screen. Settings says that Ollama's installer sets it up as a service and shows how to switch that off. The
  download percentage says which file it is of and no longer shows 0 % for steps that count no bytes (PR #2820).

**Erase, uninstall and encryption**

- The panic erase ("Panic wipe" in the app) of an encrypted library no longer says that the library is permanently
  unrecoverable: without the passphrase nothing in it can be read, but someone who has both the disk and the
  passphrase may still read it from freed disk space. The app now overwrites the key data in the library's log before that space is given
  back; in our test (Linux, ext4, a small made-up library, no import) no copy of it was left. An install that still
  has the older encryption component (sqlcipher3 0.6.2 or 0.6.3) does not do this step, and running the installer
  again usually keeps it. To replace it, use the command below this list. The old library file that each import
  replaces is not covered, and what earlier versions left on the disk stays there until it is overwritten (rows 1579,
  1627).
- The overwrite of the free disk space works after the erase of an encrypted library, from the settings page and the
  lock screen (its buttons did nothing useful there in 0.2.0 to 0.7.1), and the result says whether it ran. Three
  passes are recommended; in our tests they often left nothing readable, but not always. It can take hours on a large
  disk and does not reach everything on an SSD or a copy-on-write disk. Not tested on Windows, macOS or a real SSD
  (rows 1579, 1627).
- The panic erase and the Secure uninstall remove the copy of the library that the command `migrate-countries` keeps
  beside it, or name the folder it is in. A copy you put elsewhere with `--backup-dir` is yours to delete (row 1623).
- The Secure uninstall overwrites the free disk space as its last step, and its log is written as each step ends (row
  1646).
- The uninstall keeps, and names before you confirm, a file inside the app folder that a link in the data folder leads
  to (row 1652).
- When `DATABASE_URL` puts the library in another folder than the data folder, the app encrypts, checks and shows the
  source databases (`wiki.db`, `law.db`, `osm.db`, `medical.db`) in the data folder, where it uses them. If you have
  such a library, open Settings after the update and look at the state it shows for each one. Encrypting one needs
  free room for three copies of it and leaves a `pre-encrypt-*` copy, which Settings lists and can erase (row 1619).
  Settings also names an unencrypted library file in the data folder that the app does not use, and leaves it there:
  only you can know whether you still need it (row 1642).
- The error log says what failed without page titles, search words or folder names. Lines that older versions wrote
  are cleaned at the next start (row 1647).

To replace an older encryption component, close the app and run this line in the app's folder, with the internet on:

```
.venv/bin/python -m pip install --upgrade sqlcipher3==0.6.5
```

On Windows it is `.venv\Scripts\python.exe -m pip install --upgrade sqlcipher3==0.6.5`.

**Backups and imports**

- The import screen shows real progress inside a big backup: it counts the steps inside each backup, and says how much
  of a large table is copied and about how long that step still takes. For the whole backup it shows no time and says
  why; as a comparison it says how long the later steps took in an earlier import on the same computer (row 1663).
- The backup page, the export window, the end of an import and the question before an uninstall that wipes your data
  name the eight things a backup does not hold, with their files (rows 1751 and 1756).
- When the same backup is listed twice in one import, every backup of the list now reaches the library, and the second
  copy is listed as already merged. One damaged backup no longer costs the backups next to it: they are imported again
  by themselves in the same import, which takes longer. After a Stop they are not, and read "discarded" as before (row
  1822).
- The keyword step of a large import does much less disk work: 202 seconds instead of 1,019 in a made-up library at a
  tenth of the size of a real 1.8-million-article import, on a drive limited to 1,200 operations a second. No real
  hard disk was measured. On a fast disk with a library that fits in memory the step is slower (44 seconds instead of
  33 in our test). The imported library is the same (row 1654).
- The Import page and the diagnostics archive no longer drop the app's own locks on the library when they look at its
  files; see "Known in this release" (row 1721).

## 0.7.1 — the fixes that were ready just after 0.7.0

0.7.1 is a fix release on top of 0.7.0. It adds no analysis and asks for no re-analysis. It makes uninstalling safer
for a library kept in an unusual place, finishes what "Encrypt this corpus" covers, reads signed files, backups and
settings more strictly, and takes typed text out of most of the logs and newsletter senders out of the files made to
be sent.

**How to get it.** The update inside the app does not install this version, because a dependency range changed (row
1588): if you press Update, the app stops, installs nothing and starts your version again. Do this instead. Close the
app. In the app's folder, run `git fetch origin tag v0.7.1`, then `git merge --ff-only v0.7.1`, then `./install.sh`
(on Windows `.\install.ps1`, from that same folder). The first command can download about 200 MB. Do not use `git
pull`, even where the app's own message names it: it can give you unfinished work for the next version.

**What this release does not claim.** Rows A to C of [the 0.7 gate](product/RELEASE_0.7_GATE.md) are still open on the
same operator steps as in 0.7.0. The translated text is written by AI and says so.
**The two per-release checks:** they ran on this release's code (`544b5ec9e`, 2026-12-25), in a sandbox. The
no-telemetry claim was re-checked: the socket-importer ratchet, the airplane socket guard and the guard against
private addresses pass (101 tests); no entry joined the ratchet's allowlist since 0.7.0, and the app reaches no new
host. The update check can make one more request to `api.github.com`, which it already asked (row 1384). The encrypted
click-through walked two seeded encrypted states in through the real unlock screen, each measured encrypted at rest
before and after; 173 of 176 coverage rows verified and 3 blocked, the same three as in 0.7.0, none of them a failure.

The per-item lines are in `docs/process/release-notes-0.7.1-lines.md`.

### Known in this release

What 0.7.0 lists as known still applies, except what is fixed below: typed text in the other local logs (row 1241), a
signed file made while articles change (row 1525), encrypting a database reached through a link (row 1505), an
uninstall and a library placed by hand (rows 1499 and 1506), an AI extractor in an imported backup (row 1512) and an
old settings file (row 1513). The app now lists the unencrypted copies left after encrypting a library (row 1497); it
removes one only when you ask, except old `pre-restore` safety copies, which it still clears by itself once a later
import was checked. The update check now compares commits when the version numbers are equal (row 1384).

- **The setting `OO_NO_SCHEDULER=1` starts the app online** (row 1578): with this setting the app starts online
  instead of in airplane mode and does not ask the usual question about going online. Only a computer where someone
  set this variable is affected. Remove the setting; if you need it, switch airplane mode on right after each start.
  Affected: 0.2.0 to 0.7.1.
- **A data folder inside `.venv`, in earlier versions** (row 1506): 0.2.0 to 0.7.0 delete a library or a data folder
  placed by hand inside the app's `.venv` folder on every uninstall, although the page can say it is kept. If you have
  one, install 0.7.1 before you uninstall, or first move it out of the app folder and set `OO_DATA_DIR` or
  `DATABASE_URL` to the new place.
- **Stepping the database back by hand can delete records** (row 1586): going back nine steps or more with `alembic
  downgrade`, a command for developers, can delete records such as the stored revisions of tracked Wikipedia pages.
  Updating the app never does this. To go back, use a backup.
- **UK laws added by the address of their XML file** (row 1602): If you added a UK law by the address of its XML file
  (ending in data.xml), its stored text can be the file read as if it were a web page, with the publisher's own data
  mixed in or part of the law missing, and a change in its history can come from that and not from an amendment. In
  0.2.0 and 0.3.0 this is so for every such file; from 0.4.0 to 0.7.1 only when the app could not read the file in
  full. Check such a law on legislation.gov.uk before quoting it. The UK laws the app ships with are not concerned.
  0.8.0 no longer stores such a file; a text already stored stays until the app can read the publisher's file in full,
  and that reading can then show as a change.
- **Some pages are read less fully** (row 1588): Some pages are read less fully than before on installs whose
  installer last ran after 31 July 2026, which is when the newer page-reading library came out. A page that carries
  its article only in its machine-readable data (JSON-LD, inside a list or an FAQ) now gives no article, and a forum
  thread gives its first post only. Installs made before that date, and installs made on Linux or macOS with the core
  or analysis parts only, already worked this way and lose nothing. Articles already stored are unchanged. How many
  real pages this concerns is not known.
- **The panic erase and someone who knows your passphrase** (row 1579): The app says after a panic erase that the
  encrypted library is permanently unrecoverable. That is too strong. The erase destroys the key data in the library's
  files and deletes them, but it does not overwrite the articles, and older copies of the key data can remain in the
  free space of the disk. Without the passphrase the library stays unreadable, but a weak passphrase can be guessed.
  In our test on a small made-up library, someone with both the disk and the passphrase could still read almost all of
  it after the erase. This stays possible until the free space has been overwritten, or the disk has discarded the
  freed blocks (many SSDs do this after a while). When the disk discarded them at once, nothing was left in our test.
  Do not count on the app's own overwrite for this: after the erase of an encrypted library, the "Single pass",
  "Triple pass" and "Octuple pass" buttons do not work, because the app goes back to its start page. If someone may
  get both the disk and the passphrase, treat the library as readable. Full-disk encryption that was on from the start
  protects against someone who does not also have its key. The Secure uninstall has the same limit, and its optional
  overwrite was not tested. Tested on Linux with the ext4 file system only, not on Windows, macOS or a real SSD.
  Affected: 0.2.0 to 0.7.1 (the older versions from reading their code).

### Fixed and improved

**Uninstall, start and update**

- The Secure uninstall names a library kept outside the data folder before you confirm, and has a separate box, off by
  default, to erase it too (row 1499). If you also choose the overwrite of the free space, it runs before that library
  is erased and does not cover it. Until that overwrite has finished, the library is still there in full. To have it
  erased sooner, choose no overwrite.
- Uninstalling no longer deletes a library or data folder placed by hand inside the app's `.venv` folder unless you
  choose to erase your data; it is then overwritten first (rows 1506, 1547).
- On Linux and macOS the desktop icon no longer starts the app from a settings file `oo.env` that is damaged or
  unclear; it names the file and what to look for (row 1548). After an update from Settings the app opens the same
  library as before (row 1554).
- When the newest release has the same version number as your install, the update check compares the commits, and says
  so when it cannot tell (row 1384).
- On the page that asks for the terms or the passphrase, the notice about a data folder that also holds other files is
  part of the page, above the controls (row 1559). There, a button sends only its own answer, and what a start asked
  to encrypt ended with stays on the page until you press Continue (row 1604).
- A short program that opens the library and ends at once waits for the start to finish (rows 1562, 1563).

**Encryption and privacy**

- "Encrypt this corpus" also covers the custody log's anchor book and the app's signing keys; on a library already
  encrypted this happens at the next unlock. The app lists the unencrypted files it finds, says what each is, and
  offers to erase or encrypt one only where that is safe (row 1497). A database reached through a link is encrypted
  where its file is (row 1505).
- The panic erase now overwrites in full the databases kept beside the library when they are not encrypted (the
  custody log, and the Wikipedia, law, maps and medical papers stores), once the keys are gone, and names each one
  with what became of it. Before, they got only their first page overwritten and the result did not say so: 0.6.0 and
  0.7.0, and in 0.2.0 to 0.5.0 the main library too. If you erased an unencrypted library with one of these versions,
  its content may still be recoverable from that disk, unless the whole disk was encrypted. On Windows an unencrypted
  main library still gets only its first page overwritten, and the result says so (row 1610).
- A panic erase in a data folder that also holds other things removes every working folder the app may have left there
  after a stop (row 1615).
- The app's other logs (the source, group, discovery and keyword logs, and `audit/api.log`) no longer write what you
  type or choose, and the lines older versions wrote are cleaned at the start (row 1241). The error log, which the
  diagnostics archive holds, can still name a page title or the words of a search after a failure.
- The diagnostics archive, its reports and the Field data files leave out newsletter senders, addresses and subjects,
  folder paths with your computer's user name, and the names you typed for merged keywords. Make an older archive
  again before you send it (rows 1370, 1371).

**Signed files and custody**

- A signed evidence file, a methods appendix, a dossier file and a claim trail are each read from one state of the
  library and say when that state was read (row 1525); figures from the Wikipedia and map stores and calendar events
  are read apart, and the file says so. A very broad search stops at the app's time limit and says so (row 1179).
  Invisible control characters are shown as codes (row 1261).
- The checks of signed files read them more strictly and say why when they refuse one. Files the app writes are never
  refused (row 1489).
- The Custody tab says why its signing key cannot be used, and an import names the signing keys it placed that are
  still encrypted (row 1556).

**Backups and imports**

- A backup with a damaged country value can be imported (row 1369), an import plans its work from its own figures, not
  the backup's (row 1500), and a backup with many versions of tracked laws imports faster (row 1502). Imported map
  data is checked cell by cell (row 1545).
- Cancelling a backup removes the files that backup wrote and its log (row 1576).
- AI extractors that come with an imported backup stay off for new articles until you turn them on (row 1512). Saved
  settings always win over a settings file left in the data folder (row 1513).

**Reading and exports**

- New articles are stored with the publication date their page states (row 1588). This needs the installer, not the
  update inside the app. The app notes in its own session record, on your computer only, which versions of those two
  libraries each start used (row 1594).
- Sitemaps, law texts, OpenStreetMap change files, PubMed files and Wikipedia dumps are read through one reader with
  limits (row 1574).
- The page asks whether an article export can be made before the download starts, and says on the page when it cannot
  (row 1557).
- The technical guide no longer recommends `alembic downgrade` as the way back after an update: install the earlier
  version with an empty data folder and restore a backup made before the update (row 1586).

## 0.7.0 — medical papers, subnational law and the widening (the `0.7` cycle, version set 2026-12-19)

The `0.7` cycle adds a retraction check for the medical papers your articles cite, lets laws be filed under a
state, province, Land, canton or Indian state, and records what each OpenStreetMap cut measured on the machine
that made it. Most of the cycle went to the fixes from a full audit of the app and to
the field reports of large libraries: memory, search speed past a million articles, and the safety of backups,
restores, wipes and leftover copies. The groundwork for a faster import into library parts is built and tested,
and switched off.

**What this release does not claim.** Rows A to C of the gate,
[`docs/product/RELEASE_0.7_GATE.md`](product/RELEASE_0.7_GATE.md), close on operator steps that no sandbox can
take, and none has been taken: the USPTO patents precondition (`scripts/uspto_precondition_check.py --online`),
a real PubMed fetch and Crossref check, a second and third OpenStreetMap country tracked with measured figures,
the street view's frame budget on the reference machine, and the live robots, terms and licence check of each
subnational law source with one regional law ingested end to end. No subnational jurisdiction is tracked or
verified yet. Speed figures below come from synthetic libraries on build machines and say so beside each one.
The translated text is written by AI and says so.
**The two per-release checks ran on this release's code (`d34ad38d2`, 2026-12-24), in a sandbox:** the no-telemetry
claim was re-checked: the socket-importer ratchet and the airplane socket guard pass (84 tests). Since 0.6.0 three
entries joined the ratchet's allowlist, and none lets the app reach a new place: `src/safety/data_volume.py`, for the
IPv6 listening socket of the drive-waiting page, which never connects anywhere (row 1176); `src/ingest/pdf_child.py`,
which imports the socket module only to refuse every connection (row 1276); and the app's own session class for its
web requests (row 1534). The two new hosts, `api.crossref.org` and `ucdp.uu.se`, are each reached only on a consented
click. The encrypted click-through walked two seeded encrypted states in through the real unlock screen, each measured
encrypted at rest before and after; 173 of 176 coverage rows verified and 3 blocked, as at 0.6.0, none of them a
failure: the AI pill's "starting" and "serving" states need a local AI backend the sandbox does not have, and the
post-import content drill needs a prepared import artifact the run was not given. Nothing it found was a fault of the
app.
The per-item lines this section is drawn
from are in `docs/process/release-notes-0.7.0-lines.md` (and `release-notes-0.8.0-lines.md` for most of the
early 0.8 work below); the release notes generated from `docs/ledger/shipped.csv` carry the PR numbers.

### Known in this release

- **A Pillow advisory** (row 1242): Pillow 13.0.0, which this release and 0.6.0 ship, has an advisory
  (GHSA-rr9w-vmjp-9cg9) for a crash in its ImageMath divide and modulo, with no fixed Pillow yet. The app and the
  libraries it installs to run never use ImageMath, so the app is not affected; the dependency audit ignores this one
  advisory until 2027-01-21, when it is checked again.
- **An AI model install after a forced stop** (row 1126): on Linux and macOS, stopping the app with its own Stop
  button, closing its terminal or logging out, and on any system a forced quit, can leave an install download
  running until a later fix. Ctrl-C ends it.
- **Typed text in the other local logs** (row 1241): the app's other logs write what you type or choose: source
  searches, discovery topics, group and source names, tag patterns, tags and metadata
  (`audit/source_management_api.log`, `audit/source_manager.log`), the discovery topic and the addresses it found
  (`audit/duckduckgo.log`), the words of errors over text sent to the keyword tools (`audit/api.keyword.log`,
  `audit/api.log`), and a tracked Wikipedia page's title and the data folder's path (`audit/api.log`). These files are
  not encrypted. The panic wipe removes them from 0.7.0 on (row 1238), not before; to remove them yourself, close the
  app and delete the log files in its `audit` folder. The words stay in the old logs until 0.7.1, which rewrites
  past lines without them. Affected: 0.2.0 to 0.7.0.
- **Changes in tracked laws that are not listed** (R1136): a change that keeps the size of a law's text (say, one year
  replaced by another) is left out of the lists of changes, and a version recorded by an earlier release is not
  recognised as having only moved text. Compare the two versions in the reader to see such a change.
- **A Secure uninstall on Windows can leave your data without saying so on screen** (row 1323): On Windows, a Secure
  uninstall can leave your data in place without telling you on screen, in one narrow case: the app runs on Python
  3.12 or later, and the uninstall has to finish with an older Python on the computer. It then refuses the erase, and
  only the file `.open-omniscience-uninstall.log` in your home folder says so. After a Secure uninstall on Windows,
  read that file: if it says the erase may be incomplete, delete the data folder by hand. This comes from reading the
  code, not from a test. Affected: 0.6.0 and 0.7.0. A fix is planned for 0.8.
- **Annotations restored from a backup** (rows 1342, 1343): Treat the author shown for an annotation restored from a
  backup as unverified, and if you restored a backup that was not yours, do not export annotations from that
  installation until 0.8.
- **Key file left by an earlier interrupted export** (row 1331): an export interrupted in 0.2.0 to 0.6.0 could leave
  the signing key file and your annotations unencrypted in a hidden folder on the backup drive. This version no longer
  does that. On Linux, an export removes such folders beside it when their record shows they are this computer's; on
  Windows and macOS, and for any other, look in the old export's dated folder for a hidden folder whose name starts
  with `.bak-build-` and delete it when no export is running.
- **Airplane mode after pressing Update**: If you switch airplane mode on after pressing Update, the update still
  downloads once the app closes. This is in 0.6.0 and 0.7.0. A fix is planned for 0.8.
- **Publication times of articles already stored** (row 1406): new articles get the time their page states, but
  articles stored by 0.2.0 to 0.6.0 keep the date they were given: where the web address contains a full date, that
  date at 00:00 UTC, which can be the wrong day; in 0.2.0 to 0.5.0 every web article has 00:00. Cards and claim trails
  no longer say which article of a day came first when only the day is known. Do not rely on an order within a day for
  those older articles.
- **Two spellings of one country in posted custody metadata** (row 1348): Metadata that a program posts to the custody
  log keeps only one of two entries when a map called "jurisdictions" names one country in two spellings ("fr" and
  "FRA") with values that are not numbers. The app's own custody entries carry no such map. This is new in 0.7.0.
- **Reading a map extract with a mistyped passphrase** (row 1382): The developer script that reads a map extract
  (`scripts/osm_ingest.py`) does not check the passphrase the first time. With a mistyped one it makes a map file the
  app cannot open: delete `osm.db` in the data folder and run the script again; your library is untouched. If you
  chose another folder for your data, set `OO_DATA_DIR` to it when you run the script.
- **A press can be lost if the page closes at once** (row 1491): If you press airplane mode or confirm the emergency
  wipe and close the page or the browser at that very moment while the app is busy, the press can be lost: the app
  stays online, or nothing is erased. The airplane button changes at once, before the app has confirmed it. Keep the
  page open until the message "Offline — every new network request is refused" appears, or until the result of the
  wipe is shown. Stop collection is not affected. Affected: 0.2.0 to 0.7.0.
- **Closing the app during an emergency wipe** (row 1358): An emergency wipe that takes longer than 30 seconds is cut
  short if the app is closed meanwhile with the power button, or by logging out. Files can then be left, and a library
  that is not encrypted can be left readable. Let the wipe finish before you close the app. Affected: 0.4.0 to 0.7.0.
- **Temporary mode can leave its folder** (row 1392): `--ephemeral` keeps its data in a temporary folder, which is on
  disk on most computers, not only in memory, and deletes it when you stop the app with Ctrl-C. Closing the terminal
  window, or ending the launcher another way, leaves the folder behind (its name starts with oo-ephemeral-). Stop it
  with Ctrl-C. Affected: 0.2.0 to 0.7.0.
- **A signed file made while articles change** (row 1525): A signed evidence file, or a methods appendix, made from a
  search while the app was updating articles (an import, or the Wikipedia or law updates, for example) can hold an
  article whose text no longer matched the search when it was signed, because the matching list and the articles were
  read one after the other. The file still verifies: what it holds is what the library held when each article was
  read. Nothing in the library is affected. Until the fix, make a signed file when nothing is changing the library:
  airplane mode on, and no import, re-index or other job running in the task manager. Present in 0.2.0 to 0.7.0 (read
  in the code, not run, for 0.2.0 to 0.6.0); to be fixed in 0.7.1, where each file is read from one state of the
  library and says which.
- **Encrypting a database reached through a link** (row 1505): If you put a link (a symbolic link) in place of one of
  the app's database files, or pointed `DATABASE_URL` at a link, encrypting that database leaves the old unencrypted
  file where the link pointed. The link itself is replaced by the encrypted file, and the app does not name the old
  file. This affects 0.2.0 to 0.7.0; a fix is planned for 0.7.1. A link to the whole data folder is not affected.
  Before you encrypt, put the real file in place of the link, with the app closed. Move any files beside it with the
  same name ending in `-wal` or `-shm` too. If you have already encrypted, look for the old file where the link
  pointed. Delete it only when Settings shows that same database as encrypted and the app opens it with your
  passphrase. Deleting a file does not always remove its contents from the disk.
- **Unencrypted copies left after encrypting a library** (rows 1390, 1497): If you encrypted a library that already
  had content, look in its data folder for older unencrypted copies: files named `pre-encrypt-….db` and
  `pre-restore-….db`, and, if the library was repaired or rebuilt before you encrypted it,
  `open_omniscience.damaged-….db` and `open_omniscience.pre-rebuild-….db` (delete those two only once your library
  opens and works). The encryption panel now names these kinds of files and says that they are not encrypted; in 0.6.0
  its "Every store is encrypted" said too much. The app does not look for them or remove them for you. Delete a
  `pre-encrypt` file only when the panel shows the store it is a copy of as encrypted; its name ends with that store's
  file name, `open_omniscience.db` for your library. If an attempt to encrypt reported a failure, keep the file that
  attempt made. Keep every `pre-restore` file made since the last import that completed and whose check found no
  problem; you can delete the older ones. The app itself removes older `pre-restore` files, so copy one elsewhere if
  you may need it. Do not delete `anchors.db` or the `keys` folder: the app uses them, and they can also be
  unencrypted. The files are left in 0.2.0 to 0.7.0.
- **Installed between 22 December and this release** (row 1384): If you installed the app from the project page
  between 22 December 2026 and this release, it says it is up to date when it is not. Run the installer again.
- **An uninstall can delete a library placed in the app folder by hand** (row 1506): If you set `DATABASE_URL` by hand
  so that your library is inside the app folder but outside its `data` folder, the Full uninstall, and Customize with
  only "Also delete the app folder", now keep that library and name its folder; in 0.2.0 to 0.6.0 they deleted it with
  the app folder, although the page said your data is kept. The Secure uninstall, and Customize with both boxes
  ticked, still delete it with the app folder without naming it (see row 1499). If you put the library inside the
  app's `.venv` folder, every uninstall mode deletes it, although the page can say it is kept. Before you uninstall,
  close the app, move the library file and the `-wal` and `-shm` files beside it out of the app folder, and set
  `DATABASE_URL` to the new place. The installer never sets this, so most people are not concerned. Affected: 0.2.0 to
  0.7.0 as described (before 0.6.0, from reading the code). A fix for the rest is planned for 0.7.1.
- **A library kept elsewhere by hand after a Secure uninstall** (row 1499): If you set `DATABASE_URL` by hand so that
  your library is outside the data folder, the Secure uninstall does not erase it, and neither the page nor the
  uninstall log mentions it. The library file stays on the disk; if it is inside the app folder, it is deleted with
  that folder but not overwritten first (see row 1506). The panic wipe (Settings) does delete it; a library that is
  not encrypted is overwritten in full only from 0.6.0, and not on Windows. The installer never sets this, so most
  people are not concerned. Affected: 0.2.0 to 0.7.0.
- **Folders on a network drive**: Opening a folder on a network drive makes your computer connect to it, even in
  airplane mode.
- **An AI extractor in an imported backup**: an AI extractor that comes with an imported backup can be set to run
  automatically on new articles. After an import, look at "Custom extractors" in Settings and turn that off where you
  do not want it. The model runs on this computer, so nothing is sent anywhere. A fix is planned for 0.7.1.
- **An old settings file**: if the data folder still holds a settings file from a version before 0.2.0 or from an
  import, the app can in rare cases go back to the preferences and collection settings in that file. If a setting is
  not what you chose, set it again. A fix is planned for 0.7.1.
- **Check your connection settings after 0.2.0 to 0.4.0**: If you used version 0.2.0 to 0.4.0, check your connection
  settings: in rare cases those versions could go back to an older saved choice, protected mode and proxy included.
- **Windows shortcuts after an uninstall** (row 1296): On Windows, the app's own uninstall (from Settings, or by
  declining the legal terms at first launch) leaves the two shortcuts the installer made, Open Omniscience on the
  Desktop and in the Start menu. They point at the removed folder and can be deleted by hand; running install.ps1
  -Uninstall also removes them. Affected: 0.3.0 to 0.7.0.
- **A log folder outside the install folder** (row 1298): Uninstalling does not erase the app's log folder when it is
  outside the app's install folder: a folder set with OO_AUDIT_DIR, or, for a pip install, the audit folder next to
  the installed package. Delete the app's log files there by hand (api.log and the other .log files, rotated copies
  included), knowing a plain delete does not overwrite them. Affected: 0.7.0; for a pip install, 0.6.0 as well.
- **PDF pages left out without a notice** (row 1311): a page that is only an image, inside a PDF that also has text,
  is skipped without a notice, wherever the app reads PDFs (files you import, laws you track, the IPCC summaries).
  When a scanned PDF you import is read with the optional OCR extra, only its first 50 pages are read by default
  (`OO_PDF_OCR_MAX_PAGES`), and a page that fails is skipped; neither is reported. Notices are planned for 0.8. Until
  then, compare a long or mixed PDF with its original. Affected: 0.2.0 to 0.7.0 (the IPCC summaries since 0.6.0).
- **Annotations after a restore on a new machine** (row 1307): a restore places the key that signs your annotations
  only when the backup holds both halves of its pair. The key has only one half if it was made without the optional
  post-quantum library. Such a key is not placed and stays in the backup, so on a new machine your old annotations
  read as signed by another installation. For the custody key this is fixed (row 1304, below), except where the
  custody log shows a post-quantum half that the backup does not hold.
- **Custody chain names in a backup** (row 1306): a backup can give its custody chains any name it likes; the name
  proves nothing about who signed them.
- **A crafted backup can carry wrong article hashes** (row 1313): after you restore a backup made to mislead, a
  genuine text can be skipped as already stored (0.2.0 on), and "Record them, marked late" in the custody log can sign
  a wrong hash (0.4.0 on). No verification passes falsely, and the methods appendix now computes its hashes from the
  stored text and marks a kept hash that does not match. Restore only backups you trust.

- **Scripts that call the app** (row 1078): every request that changes something must now carry the token the
  app makes at each start, in the `X-OO-Action-Token` header; the app's own pages send it for you. Read it again
  after a restart (the quick start shows how).
- **Your browser's own copies** (row 1025): the app now tells the browser to keep no copy of what it shows. Up
  to 0.6.0 your articles, search results and searches could stay in the browser's cache, unencrypted, even after
  a panic wipe: clear the browser's history and cached files once if you want them gone.
- **Open search tabs** (row 1027): with search history off (the default), tabs saved in the browser by an earlier
  version are removed the first time 0.7 loads.
- **Annotations from backups** (rows 1079, 1028): an annotation restored from a backup this installation did not
  sign is marked "imported" and never signed as yours. Annotations an earlier version adopted that way carry no
  mark: remove any you do not recognise before you export.
- **A store from the first weeks of the project** (row 1029, about 4 to 12 June 2026, never upgraded by hand) is
  corrected once at its next start; every value cleared is kept in a list you can download.
- **Bundles made from large searches** (rows 1135, 1136): bundles and appendices made by 0.2.0 to 0.6.0 from a
  search over 20,000 matches held only the best 20,000; make them again with 0.7.0, which holds every match or
  refuses past 100,000.
- **Bundles made from searches Search widened to other languages** (row 1214): bundles and appendices made by 0.4.0
  to 0.6.0 from a search read its words literally and could hold fewer articles than Search listed; make them again
  with 0.7.0, which reads the query as Search reads it.
- **Bundles and appendices made from a filtered search or analysis window** (row 1223): those made by 0.2.0 to 0.6.0
  ignored the source, language, date and other filters set beside the query; make them again with 0.7.0, which applies
  the filters and names each one in the file.
- **Hashes in a methods appendix** (row 1313): the Content SHA-256 column printed by 0.2.0 to 0.6.0 is the hash the app
  keeps with the article, which for many web pages (and for hazard reports, from 0.3.0) is not the SHA-256 of the stored text; make
  the appendix again with 0.7.0, which computes it from the stored text.
- No analysis stage changed version in this release, so no re-analysis is asked for.

### Security and privacy

- **Offline checkers** (rows 1227, 1228): `verify_custody.py`, `verify_claim_trail.py` and `verify_evidence.py` end
  every check of a bundle with a RESULT line built from the exit code alone; text quoted from a bundle is cut or wraps
  with an indent (on a terminal 80 columns or wider, only the hex digits of a long key or hash can still start a line
  at the left margin), so it can no longer draw what looks like a second verdict; the RESULT line, always last, is the
  answer; and the signer lines show the keys the signature was checked with. In 0.2.0 to 0.6.0 a crafted custody or
  evidence bundle (and in 0.5.0 and 0.6.0 a claim-trail bundle) could show a false "VERIFIED : True" line; the exit
  code still gave the checker's own result. Before 0.6.0 the custody checker itself could also pass some bundles that
  had been changed, and could print a post-quantum signer key that the check had not covered after that half had been
  removed (even with --pin); 0.6.0 fixed both, and refuses bundles exported by 0.5.0 or earlier, which carry no signed
  head (export them again).
- **The first-run guide shows what going online contacts** (row 1404, audit A13a-4): the guide's last step, "Go online & start
  collecting", went online at once under a shorter text than the usual question: it listed this computer's local
  addresses but not the sites the app would contact, nor whether they would see your address. It now shows the same
  list as that question, from the same piece of the page, and its button waits until the list is complete. Affected:
  0.4.0 to 0.6.0 (before 0.4.0 the usual question had no list either). Nothing was contacted before the click.
- **The airplane button no longer says "online" before the app knows** (row 1405): for the first seconds after a start it could show
  "online" while the app was offline, and a click then asked nothing and stayed offline. It now keeps the offline mark
  until the app has answered, and asks for that answer at once. And "Run now" asks about running jobs first and the network last, so airplane mode
  switched on in between is not undone by it. Affected: 0.6.0 and earlier.
- **Search text out of the API log** (row 1237): searches and exports no longer write what you typed into
  `audit/api.log`, which now notes only the search's length and whether it used operators; at start-up, lines older
  versions wrote are rewritten without it, every other line kept. Affected: 0.2.0 to 0.6.0; copies of the log made
  before the update, and lines printed to a terminal or service journal, keep the old text. Other logs still record
  their own queries: the source search and the web discovery logs (`audit/source_management_api.log`,
  `audit/duckduckgo.log`). The `audit/` folder sits in the install folder, outside the data folder; since row 1238 the
  panic wipe overwrites and removes the app's log files in it, rotated ones included (every file, for a source
  checkout's own `audit/`), and names any file it could not remove or kept as not the app's.
- **No saved login goes out with the app's web requests** (row 1534): the app sent logins saved in a `.netrc` file
  (`_netrc` on Windows, where tools such as curl and git keep passwords) with its own web requests. It now sends none.
  Affected: 0.2.0 to 0.6.0, only if you have such a file in your home folder or one named by the `NETRC` setting. A
  site named in the file received the login saved for it when the app contacted that site; with a `default` entry,
  every contacted site the file does not name received that one. Update first, on every computer where you use the
  app. Then, if the file has a `default` entry, change that password wherever you use it; for each site the file
  names, change the password if the app contacted it over plain http. In protected mode too, such a login could tell a
  site who you are. If your package mirror's login is only in `.netrc`, put it in the mirror's address in your pip
  settings, and in uv's own settings for the vLLM install.
- **What going online contacts, in the legal documents and the manual** (row 1470; #2755): the privacy policy, the
  legal notice and the manual now say which sites the app contacts once you agree to go online, and what some
  functions send. In 0.2.0 to 0.6.0 they named only your own sources and local AI. The legal documents go from version
  1.0 to 1.1, so the app shows them once more: accept them, or choose Not now and it asks again at the next start.
  What the app connects to has not changed.
- **The panic wipe erases the app's log folder** (row 1238): the panic wipe overwrote and removed the data folder
  only, so the app's log folder (`audit/`, in the install folder) kept its logs, which could hold what you typed into
  searches and exports, while the page said "Local data crypto-erased. Restart the app." It now also overwrites and
  removes the app's log files there, rotated ones included (every file, for a source checkout's own `audit/`), and the
  result names the log folder and any file it could not remove, removed without overwriting (a link, a hard link, a
  failed write) or kept as not the app's (the first 20 of each on screen, with how many more). The same limits as the
  rest of the wipe apply: an SSD or copy-on-write drive can keep old blocks, and copies of the logs and lines printed
  to a terminal or service journal are out of its reach. Affected: 0.2.0 to 0.6.0. If you ran a panic wipe with one of
  them, the logs are still in the `audit/` folder of the install folder (site-packages for a pip install): delete the
  app's log files there (api.log, duckduckgo.log, source_management_api.log and the other .log files the app writes,
  rotated copies such as api.log.1 included) rather than the whole folder, which another program may share, knowing a
  plain delete does not overwrite; or run the 0.7.0 panic wipe, which overwrites them but also erases your current
  data, corpus and keys included.
- **The log clean-up runs only when the server starts** (row 1255): the one-time clean-up of old search text in
  `audit/api.log` could also be run by background re-analysis workers and command-line commands, and when one ran it
  beside a running app it could replace the live log file, so the app's later log lines were lost until a restart. It
  now runs only when the app's server starts. Affected: builds after row 1237, none released.
- **Changes need the app's own token** (rows 1078, 1034, 1120): every request that changes something must carry a
  token the app makes at each start; the panic wipe, the uninstall and declining the legal documents, which a plain
  request could trigger before, are accepted only from the app's own page, and the panic wipe and uninstall also work
  from the lock screen; the Quit button of the "waiting for the data drive" page is accepted only from that page.
  Stated limit: a program running on your computer can still read the token and send the same requests (it could
  delete the files itself anyway). Affected: from a web page you visited, 0.2.0 to 0.4.0 (0.5.0 and 0.6.0 also refused
  a page whose stated origin named no site, or one on another local port); from another program on this computer with
  a plain request (no token), 0.2.0 to 0.6.0; the Quit button, from a web page you visited, 0.5.0 to 0.6.0.
- **Less kept in the browser** (rows 1025, 1027, 1077): no browser cache of pages and answers; with history off, no
  open search tabs in the browser's storage and no last search in simple mode's session storage; the panic wipe
  removes the personal entries the page kept in the browser. The wipe messages no longer claim to clear the browser's
  cache. The browser's own history (the addresses of pages the app opened) is out of the app's reach: clear it
  yourself.
- **Crafted files** (rows 1033, 1035, 1036): a trail bundle or a backup built to exhaust memory is refused with a
  plain reason, and each compressed text expands only to the size it declares; one declaring more than 256 MiB is
  refused, including one an older version stored.
- **Imported annotations** (row 1316; also on the 0.6.0 release line): imported and restored annotation records are
  read more strictly, records already stored included. The annotations panel shows an imported author with their whole
  key, and says "you" for your own. In 0.2.0 to 0.5.0, treat who an imported annotation says it is from as unverified
  until you update, then look at your imported authors.
- **Going offline stops an AI model install** (row 1026): airplane mode, the kill switch or going offline used to
  leave an install download running while the app showed it was offline; now each stops it at once. An install you
  started while the AI download window was open keeps downloading past the window's deadline until it finishes, you
  close the window, press the window's Stop or go offline; the window and the network indicator say so and show Stop,
  and the network log records it. (Known: row 1126, above.)
- **Middle-click** (row 1037) on an external link now asks before it opens, as a click does.
- **Signed evidence** (rows 1135, 1136, 1189, 1202, 1180 part): bundles and appendices made from a search hold every
  match and say so, or are refused past 100,000 matches; a save from a list or a dossier is checked against the very
  articles the review showed, not only their count; an article id too large for the database is refused as an invalid
  request. (Leaving out set-aside articles,
  rows 1178 and 1188, shipped in 0.6.0.)
- **Evidence from a search reads the query as Search does** (row 1214): a methods appendix or signed evidence bundle
  made from a search holds exactly the articles the query matches as Search reads it, including the forms in other
  languages Search adds, the meanings you pinned and the NEAR distance; the file records how the search was read, and saving a signed
  evidence bundle is refused if the search matches other articles since its review. In 0.4.0 to 0.6.0 these files read
  the query's words literally, so they could hold fewer articles than Search listed.
- **Exports from a filtered view hold that view** (rows 1180, 1223): a signed evidence bundle or methods appendix made
  from Search or the analysis window holds only the articles that pass the filters set beside the query, and the file,
  its review and the appendix name each filter. A view that includes quarantined items is refused and says so.
- **Exports hold what the "Show" choice shows** (row 1335): the choice above the analysis window's list (web articles,
  Wikipedia, newsletters, statistics, cited sources) now narrows every file exported from that window (CSV, JSON,
  methods appendix, signed evidence), and the choice is named beside the export buttons, in the signed file and in the
  appendix. "Cited sources" now shows only cited sources for a search; before, it showed every article, and "Web
  articles" also counted cited, law and (from 0.3.0) hazard sources. Affected: 0.2.0 to 0.6.0.
- **Collection settings** (row 1312): "Start automatically on launch" is gone. It was saved and did nothing: the app
  always starts in airplane mode with collection off. "Interval (minutes)" appears only when continuous collection is
  turned off in the saved settings, the only case in which it is used.
- **Methods appendix text and hashes** (rows 1181, 1313): notes, titles, source names, addresses and the case name are
  shown as text and can no longer add lines, columns or links of their own; the Content SHA-256 is computed from the
  stored text, and a new column says what the hash kept with the article is.
- **Capped CSV exports say so** (row 1137): every row of a search's CSV export says whether the search reached its
  cap ("Cap Applied") and how many articles matched in total ("Matches Total", empty when that could not be
  counted), and such a file is named
  `articles-capped.csv`; before, only the download's headers said so, and a browser drops them. Affected: all
  versions with the search cap.
- **A capped CSV export with no article left in it** (row 1259): when the filters left nothing to list, only the file
  name said the export was capped. Every CSV export answer now also carries the two cap values as headers
  (`X-OO-Cap-Applied`, `X-OO-Matches-Total`), which a script can read; a browser download still has only the file name
  to say so.
- **The data-drive waiting page on IPv6** (rows 1176, 1177): with `OO_HOST` set to an IPv6 address, the waiting page
  now shows on it and the printed address is a URL with brackets. Affected: 0.5.0 and 0.6.0.
- **Stated warnings** (rows 1062, 1068): the newsletter import says "known tracker parameters are stripped;
  per-recipient tokens can remain", and the manual and startup log warn that `OO_HOST` set off loopback gives
  every device that can reach it full control.
- **Reading feeds and checking pictures** (rows 1328, 1340): the feed fix that 0.6.0 ships for hostile or tampered
  feeds (see its Security list) is in this release too. The image check now reads JPEG, PNG, GIF, BMP, TIFF, WebP,
  JPEG 2000 and AVIF pictures, told apart by their content, and answers any other kind as not a readable image.
  Before, in 0.2.0 to 0.6.0, checking an untrusted image could start another program on your computer.
- **The wipe command and the recorded data folder** (row 1403; #2765): the app itself now reads the data folder
  recorded for the install, the one chosen at first launch or given to the installer. Before, only `scripts/launch.sh`
  read it, so commands typed in a terminal and every start on Windows used the default folder. On such an install
  `open-omniscience panic` erased the default folder, said "Wiped" and left the real library untouched. Now it erases
  the folder the app uses, asks which one when two folders hold a library (or erases both with `--both`), and never
  reports success when it erased nothing or when the library is still there. If you ran that command on an install
  with a custom data folder, check that the folder is gone. No start opens another library than before: when the
  default folder already holds one, it keeps opening, and a notice in 12 languages names both folders. One exception,
  as in 0.6.0: when both folders hold a library and the app was started on Linux or macOS with the `open-omniscience`
  command, the restart after an update made inside the app can open the recorded one, without a message. Nothing is
  deleted; close the app, then start it with the command again to open the other. The emergency wipe inside the app
  was not affected. Affected: installs given a folder at install time, 0.2.0 to 0.6.0; folders chosen at first launch,
  0.4.0 to 0.6.0.
- **Countries missing after an import** (row 1401; #2797): importing a backup, a full re-index and the indexing of
  left-over articles did not store the country and city of each keyword's source. Figures by country left those
  articles out: Trends and top lists filtered by country, the country and city tables of the Insights map, the World
  map's keyword mentions, the bulletin's coverage by country, and the place beside a text snippet. Article counts,
  tone by country, unfiltered figures and search were right. Imports and re-indexes now keep both. A library that
  already has such keywords shows a notice with one button, "Fill in the missing countries": it works offline from
  what is stored, can be stopped and continued, and never starts by itself. It took about 3 seconds per million
  keyword mentions on a fast disk (synthetic encrypted library); hard disks were not measured. Affected: 0.2.0 to
  0.6.0.
- **Collection follows a change of the fetch mode** (row 1349; #2787): when you change the fetch mode or the proxy
  while something is being fetched, collection, downloads and checks stop and say why, no further request goes out
  under the old setting, and what that request brings back is discarded (a map or Wikipedia dump download keeps the
  part it already has). A request already waiting for a site can take up to about 30 seconds to end, or longer if the
  site sends very slowly. No source is marked as failed, and the new setting is used from then on. A job made of
  separate requests, such as Wikidata lookups, may go on with its next request under the new setting.
- **Proxy settings** (rows 1327, 1400; #2787): in protected mode every SOCKS address leaves the looking up of site
  names to the proxy, whether you typed `socks5://` or `socks5h://`; Settings keeps what you typed and shows the
  address in use. An address the app cannot use is refused when you save it, with the reason in plain words, and one
  saved earlier shows the same reason and is never used.
- **Moved clauses in tracked laws** (R1136; #2787): a new version of a law that only moves lines around is now flagged
  wherever law changes are listed or counted ("reordered; order not compared", or "lines moved; none added or
  removed"), and is never shown as no change. Before, a clause moved from one list to another, for example from
  "prohibited" to "permitted", went unnoticed.
- **Comparing two versions** (row 1280; #2787): comparing two versions of a watched Wikipedia page or a tracked law is
  bounded in time. Before, a crafted edit could hold the app for minutes (up to 197 s measured). A change past the
  bound is shown as too large to compare, never approximated. A moved section may now be listed as removed in one
  place and added in another.
- **What an evidence review says about a search** (rows 1256, 1257; #2765): for a search with a quoted phrase, a
  hyphenated word, a prefix, a NEAR group or a filter, the review and the methods appendix name those parts as
  searched as typed, and list the distance each NEAR group set for itself. Only development builds of 0.7.0 said
  otherwise; no release did.
- **Airplane mode, Stop and the wipe act at once** (row 1337; #2793): airplane mode, Stop collection, the power button
  and the emergency wipe no longer wait behind slow searches or exports, and going offline wins over an earlier
  request to go online that is still waiting. With 60 large exports asked for at once, each control took about 31
  seconds; now a second at most. The emergency wipe takes the app offline first, leaves it offline if the erase fails,
  and ends the helper processes and the AI servers the app started. The app makes one article export at a time and
  refuses a second until the first has finished. Affected: 0.2.0 to 0.6.0.
- **Feeds read in a separate, limited process** (rows 1339, 1341; #2805): RSS and Atom feeds are read in a process of
  their own, held to limits of time, memory and size, and ended at once by Stop, airplane mode, the panic wipe or
  closing the app. A feed that could not be read is shown as such in Coverage and tried again later; it never counts
  against its source. Feeds written in UTF-16, which used to look empty, now give their articles.
- **robots.txt read within limits** (row 1407; #2805): a site's robots.txt is read within limits of size, time and
  number of rules. When it cannot be read whole, the app fetches nothing from that site until it has asked again. An
  address of more than 8,192 characters is not fetched.
- **An import leaves your settings alone** (row 1487): importing a backup no longer changes this computer's settings.
  Before, when you had never saved your own, an import could take over the backup's: the fetch mode and proxy, topic
  discovery, custody anchoring, automatic collection, and preferences, AI settings included. They now stay in the
  backup, and the report names the files left there. If the data folder still holds a settings file from such an
  import, the app names once the areas where your settings are not the defaults: check that they are your own choice.
  Affected: 0.2.0 to 0.6.0.
- **An export keeps your key file off the drive** (row 1331): the signing key file, annotations, settings files, logs
  and the custody log are prepared in the app's own data folder and no longer placed unencrypted on the backup drive
  while an export runs. An export therefore needs some free space on the app's disk too, and says so when it is short.
  If your library is not encrypted, the export window says that a temporary unencrypted copy may be on the drive while
  it runs. Affected: 0.2.0 to 0.6.0.
- **What the encryption panel covers** (row 1390): the panel no longer says "Every store is encrypted". It says which
  stores are, and names what is not: older copies left from before the library was encrypted, and ordinary files such
  as annotations, bulletins, word lists, logs and downloads. No further file is encrypted or removed by this change.
  Affected: 0.6.0.
- **Files made to be slow to read** (rows 1387 to 1389): a page, a Wikipedia text or an evaluation file made to be
  hard to read no longer keeps the app busy: names, wiki headings and links are read once, in order, with the same
  results.
- **Requests that read a folder you choose** (row 1508): The three requests that read a folder you choose (the folder
  picker, the import checklist and the backup panel) now answer only the app's own page and programs on this computer.
- **Links ask before they open** (row 1330; #2792): the reader's "view this revision" link (0.4.0 to 0.6.0) and the
  links of a bulletin opened from the app (0.3.0 to 0.6.0) opened the outside site without asking. Every link to
  another site now asks in both.
- **What you review is what is signed** (rows 1314, 1319, 1332): saving a signed evidence file is refused, with the
  reason, and the review is shown again when the way the search is read, the dossier's own names, totals or places, or
  the signing key changed since the review. In 0.6.0 a dossier that changed, and in 0.5.0 and 0.6.0 a replaced key,
  signed unseen.
- **The script uninstall finds your data, and deletes only the app's** (rows 1324, 1333; #2803): `./install.sh
  --uninstall`, the "Uninstall Open Omniscience" icons and `install.ps1 -Uninstall` now find your data where the app
  keeps it and name the folder before the first question. They offer to delete it only when every name at its top, and
  inside the app's own folders there, is one the app uses. If they cannot tell where your data is, if its drive is not
  connected, or if there are two libraries, they delete no data and name the places it may be. Before, a folder chosen
  on the first-launch page or with `OO_DATA_DIR` could be missed while the script said the data was deleted, and a
  chosen folder that also held your files could be deleted whole. Affected: install.sh from 0.2.0, install.ps1 from
  0.3.0, both to 0.6.0.
- **`install.ps1 -Uninstall -Yes` keeps your data** (row 1325; #2803; Windows): it deleted the app folder's `data`
  folder, library and signing keys included, without asking (0.3.0 to 0.6.0). Deleting data now takes two answers
  typed at the keyboard, and `-Path` stops when the app is not installed in the folder you name.
- **The Windows script uninstall keeps the Python it installed** (row 1334; #2803): another copy of the app may use
  it. The script names the folder, so that you can delete it if you have no other copy. Affected: 0.3.0 to 0.6.0.
- **The panic wipe stays inside the data folder** (row 1326; #2803): a folder mounted inside the data folder from
  another place is no longer emptied at its real place; it is named in the result, which then says the erase is not
  complete. Only files known by the app's own names are still erased there. Affected: 0.2.0 to 0.6.0 (in 0.6.0 only
  for a folder of the same disk).
- **The panic wipe removes the default data folder again** (row 1352; #2803): in 0.6.0 it erased the library and the
  keys but left the folder and, in it, a Hugging Face sign-in token if you had saved one. If you used the panic wipe
  in 0.6.0, check that the folder is gone, delete what is left, and revoke the token in your Hugging Face account.
- **A data folder set without a full path** (row 1391): the Secure uninstall now also erases a data folder set by hand
  as, for example, `OO_DATA_DIR=mydata`. Before, that data stayed readable on the disk although the page said it would
  be overwritten; in 0.2.0 to 0.5.0 a folder of that name in your home folder could be erased instead. The installer
  always writes a full path. If you removed the app this way, look for that folder below the folder the app was
  started in. Affected: 0.2.0 to 0.6.0.
- **The release run leaves airplane mode on** (row 1410; #2803): the run (Settings, Diagnostics) asks to go online at
  the start and goes online only after its backup and test restores, which can take hours. If you turn airplane mode
  on in the meantime, it now stays offline, says so in its report and skips the parts that need the network. Before,
  it turned airplane mode off again and started collecting (0.4.0 to 0.6.0; there, stop the run before you rely on
  airplane mode).
- **Your watches and themes stay out of the files you send** (row 1234; #2803): the diagnostics archive, the reports
  in it that can be downloaded one by one, the Field data cards file and the Bulletin reports no longer carry the name
  or the search text of a watch you saved, nor the keyword themes you made; they say so and keep the counts. Some
  still list articles that matched, from which a reader may guess the subject, and a sentence beside the two buttons
  says what the files still name. Files you already saved are not changed: check them before you share them. Affected:
  0.2.0 to 0.6.0.
- **Uninstall on a pip install** (row 1288; also on the 0.6.0 release line): the Full and Secure uninstall modes
  deleted the whole Python packages folder the app was installed into when it was installed with pip from a wheel or
  source archive on the Releases page. The app folder is now deleted only when it is the app's own install folder;
  otherwise it is kept, and the preview, the confirmation and the result say so and why, with `pip uninstall
  open-omniscience` on a pip install. Installs made with git and install.sh, or with the offline installer, were not
  affected. Affected: 0.2.0 to 0.5.0 (wheels were published for each); fixed in 0.6.0.
- **Uninstall and other disks** (row 1289; also on the 0.6.0 release line): the in-app uninstall (Settings, or
  declining the legal terms) no longer goes into another disk or mount point found inside the folders it removes:
  anything there on another disk or file system, a mount point, or on Windows a junction or volume mount point, is
  kept untouched, and the preview and the uninstall log name it (in Secure mode your data folder and columnar store
  are still wiped wherever they are, as you chose them). On Windows a OneDrive placeholder, a deduplicated or a
  compressed file counts as an ordinary file: a Secure overwrite of a cloud-synced file may reach only the local copy.
  Affected: 0.2.0 to 0.5.0 (on Windows, Secure mode only, with a junction or a mounted drive folder inside the data
  folder; this rests on reading the code).
- **The command-line uninstall and other disks** (row 1305; the 0.6.0 list names it as row 1301): `./install.sh
  --uninstall`, also run by the uninstall icons on Linux and macOS, and `install.ps1 -Uninstall` no longer go into
  another disk, a mount point or, on Windows, a junction found inside what they remove, which could delete what was
  there. Anything like that, and anything whose identity cannot be read, is kept with the folders holding it; a link
  is removed as a link and never followed; what you were asked about is checked again just before it is removed; and
  the script lists what it kept and why. Affected: `install.sh` in 0.2.0 to 0.6.0, `install.ps1` in 0.3.0 to 0.6.0.
- **Other Python environments in the app folder** (row 1302): the Full and Secure uninstall modes now keep the app
  folder when it holds any Python environment other than the app's own `.venv`, and the preview and the result say
  why. Before, only the environment the app was running from was recognised, so another one inside the app folder
  would have been deleted with it. An environment inside your data folder or columnar store follows what you chose for
  those.
- **The Decline warning** (row 1290): the warning on the first-launch legal step no longer says that declining deletes
  "all of its files and data on this machine". It now says, in all 12 languages, what the uninstall removes and what
  it keeps, and tells a pip install to remove the program with pip. This change did not alter the legal documents; row
  1470, above, did, so the app shows them once more.
- **Key files read with a bound** (row 1293; also on the 0.6.0 release line): a key file placed in the app's data
  folder could make an evidence export, a methods appendix with its bundle, or a custody signature take minutes before
  the app refused it, and in builds after 0.5.0 a backup carrying such a key file could make its import take minutes.
  The app now reads a key file only in the forms it writes itself, refuses any other first, and an import names the
  reason a carried key was left out. Affected: 0.2.0 to 0.5.0; fixed in 0.6.0.
- **An unusable evidence key is named** (row 1199): a methods appendix asked to include its signed evidence bundle,
  and a signed evidence export, say in your language that the evidence signing key could not be used, so nothing was
  signed and no new key was made, when the key file is damaged, of another kind, or uses an algorithm the app cannot
  read. Before, the appendix with a bundle answered with a bare server error in every such case, and the export did so
  for every such key before 0.5.0 and for a key using an unknown algorithm in 0.5.0.
- **PDFs read in a separate, limited process** (rows 1275, 1276): pypdf is now 7.4.2, which fixes the case of the
  pypdf advisory (CVE-2026-150312), and the text layer of every PDF (files you import, PDF pages of laws you track,
  the IPCC summaries) is read in a separate process that holds no key, settings or network, is stopped after about two
  minutes, and is capped at 1 GB of memory on Linux and Windows (on macOS the time limit is the only bound); at most
  two are read at once. A PDF of more than 5,000 pages, or with more than 4,000,000 characters of text, is now refused
  as a whole, with the reason. A PDF that earlier versions imported with some pages silently missing is now refused as
  a whole, and the import report says why; for a law you track, the last good copy stays current and the law's status
  says its latest fetch was not fully read. Costs: about 0.2 s more per PDF in one test on one machine; a scanned PDF
  with such a page is not sent to OCR either. Stated limits: copies stored by earlier versions may be missing pages
  and are not re-checked; with the optional OCR extra, an imported PDF with no text layer is still rendered in the
  app's own process. Affected: see the 0.6.0 Known line (0.2.0 and 0.3.0 with the [pdf] extra, 0.4.0 to 0.6.0).
- **No test reaches the internet** (rows 1281, 1294): the test suite now fails any test that opens a connection
  outside the machine it runs on, naming the test and the address; one test had let the Wikipedia live lane connect to
  stream.wikimedia.org during a test run. The tests that run page code through Node pass it as a file, so they run on
  Windows too. The app itself is unchanged.

### Medical papers and patents (row A)

- **Retraction check** (rows 1001, 1002, 1050): one click sends the DOIs of the papers kept here to Crossref
  (which includes Retraction Watch), after the network consent; each paper then shows what Crossref listed and
  when, or that it was not checked, and keeps earlier answers with their dates when the answer changes. No
  account, no key, no contact detail sent.
- **Patents precondition**: `scripts/uspto_precondition_check.py` checks whether USPTO bulk patent files can be
  downloaded without a key and writes the gate row with its verdict. Patents stay blocked until it is run.

### OpenStreetMap (row B)

- **Cut figures** (S07-02, row 1013): the diagnostics file records what each country cut measured (extract size,
  reader, seconds, objects kept, finish time, and the kind of computer, never its name); a cut that did not finish
  says "not measured" and why.

### Laws (row C)

- **Subnational law** (row 1000): a law can be filed under a state, province, Land, canton or Indian state (ISO
  3166-2), and the coverage report places 130 regions of five families, each in exactly one state. The vetting
  board lists 8 candidate sources; a source with no explicit licence enters only under R1007's conditions. No
  region is tracked or verified yet (operator step).
- **Comparing two versions of a law** (row 1278): no longer holds the app for tens of seconds (crafted text: 26 s and
  23 s before, under 0.5 s now; a few seconds for a million lines, which took 22 s). When a changed part is too large
  to align quickly, the changed lines are found by counting, and the comparison starts with notes saying so; a version
  that only reordered the text is not sent for an AI summary, and a removed line starting with "--" or an added line
  starting with "++" is no longer dropped.

### Backups, restores and your data on disk

- **Leftover copies** (rows 1046, 1048, 1107, 1108, 1087, 1088): safety copies left by a failed restore and
  full-size copies left by an interrupted encryption are listed under Import, Safety copies, with a Delete button
  that asks first; a copy in use or still being written is never deleted, and an unencrypted one is overwritten
  first.
- **Annotations and settings files** (rows 1028, 1052, 1053): a damaged annotations, collapse or dismissal file is
  kept beside the original under a dated name and never written over; a restore merges annotations one by one.
- **Volume backups** (rows 1031, 1057): the re-read after writing (the "verify" option) says "Verified" only when it
  could re-read past the computer's file cache, "Written and re-read" otherwise; before, a backup marked Verified may
  have been re-read from that cache (0.4.0 to 0.6.0). Starting a backup never removes or writes over an earlier one.
- **Power cuts** (rows 1072 to 1074): on macOS each point where a file is said to be on disk also flushes the
  drive's cache (about 1.9 ms each on the CI runner); after a restore the library's folder is flushed too, so a power
  cut right after a restore no longer brings the old library back; a restore or a volume backup that runs out of room
  no longer suggests the volume backup.
- **Encryption and restore messages** (rows 1047, 1022, 1023): a full drive is named as such; a store in use says
  so instead of "disk I/O error".
- **Model files on Windows** (row 1004): before the originals are deleted, every copy is read again byte for byte;
  a mismatch deletes nothing. On macOS, and on Linux drives without a real change time, the same check runs.
- **Model files on Windows, held while checked** (row 1016): each copy is held open from just before its check until
  the originals are deleted, so other programs can read it but not change, rename, replace or delete it; where the
  hold cannot be taken or the drive does not enforce it, no original is deleted and the app says why. Stated limit:
  kernel drivers that skip Windows' sharing checks, programs on a file server that holds the folder (Samba, NFS,
  WSL's disk through `\\wsl$`) and other computers reaching it over NFS are not stopped.
- **Encrypt at the next start** (row 1021): when encrypting needs room for three copies of a store and only two fit,
  Settings offers to encrypt at the next start instead (a 130 GB library: about 260 GB free instead of 390 GB). No
  passphrase is written down; at that start the app says the library is not encrypted yet, asks for the passphrase
  twice and offers to start without encrypting; while it encrypts the app is unavailable. If another program has the
  library open or writes to it, if changes an earlier stop left in its write-ahead log cannot be saved first, if the
  library cannot be opened for the check, if its quick check finds a problem, or if a rollback journal lies beside
  it, nothing is encrypted, the library opens as usual, the request is removed (if it cannot be, the app says the
  next start asks again) and the app says why. Any other failure before the swap leaves the library as it was and
  the page asks again; the encrypted copy is still checked before the original is replaced, and a failed or
  interrupted run may leave a snapshot and an unfinished copy beside it (Settings lists them). A library with parts
  is encrypted only from Settings; other stores are encrypted the same way at that start where it can be proven that
  nothing has them open, otherwise at a later unlock with room for three copies. Stated limits: a write by another
  program in the moment before the encryption takes its lock makes it refuse, and nothing is lost; on a drive that
  keeps file times only to the second or coarser (FAT), a change another program saves, with its write-ahead log
  emptied, within one tick between the end of the encryption and the swap is lost (row 1224 closes this).
- **The custody key comes back from a backup at default settings** (row 1304): an import now restores the custody
  signing key when post-quantum signing was never on, which is the default, and marks it as restored without a
  post-quantum half, in the import report and on the Custody tab. Before, it refused the key as half of a pair. As
  with every restored signing key, nothing it signed is called this installation's own. In an install that is not
  encrypted, a custody key restored from an encrypted backup stays encrypted: new custody records wait until you set
  `OO_KEY_PASSPHRASE` to the passphrase of the installation that made the backup and restart the app. Keep it set at
  every start, because the app then encrypts its other signing keys with it too. The import report names the keys;
  nothing is lost.
- **Backups whose tables cannot be read** (rows 1184, 1185, 1193 to 1196, 1200, 1207, 1208): a backup the app did not
  make, or a damaged one, whose tables cannot be read the way the app writes them is refused before anything is
  written, in words that name the table and, where it applies, the column; before, such a backup could stop the
  restore part-way with a database message, or make it run far longer than its size. A backup whose custody log is
  refused says so in the import summary, naming the custody log, while the rest is imported. Names a backup chooses
  for its own columns and indexes are always read as names, never as part of the restore's own queries. Affected:
  0.6.0 and the earlier releases that had these restore steps.
- **Saving while another program holds the file on Windows** (row 1063): saving most of the app's state files no
  longer fails at once when another program (a search indexer, an antivirus scan, a backup tool) briefly holds the
  file open: the app tries the final step again for up to two seconds, then reports the error as before, with the old
  file whole. The error log and the corpus lease keep a single try on purpose, and a few files are still saved by
  older code (job progress, the custody queue, bulletins, calendar feeds, KPI records). Affected: 0.2.0 to 0.6.0.
- **One unencrypted file, one engine at a time** (row 1019): while the app holds an unencrypted database file through
  its encryption library (merging a backup, sealing an import's staged copy), its own standard opens of that file
  are refused, and on Linux and macOS it first checks that nothing else of its own has the file open. A refused
  step stops before anything reaches the library and can be retried. Stated limit: where the app cannot list its own
  open files (Unix systems other than Linux and macOS, or Linux without /proc), importing a backup whose library is
  not encrypted, and merging a backup on an install that is not encrypted, do not work in this build. No released
  version was found to have one library remove or shorten a file the other was still using, on a path you could
  reach.

### Search and speed

- **Searches that said too little** (rows 1030, 1054, 1055, 1140, 1141): a search made only of exclusions is
  refused instead of listing everything; a minus in front of a word now excludes it; a date range says how many
  undated matches it leaves out; summaries, translations and AI keywords over a search cover every match up to
  20,000 and say so past that.
- **Common words and short prefixes** (rows 1093, 1104 B, 1106): for words and two- or three-letter starts found in
  100,000 articles or more, the app keeps each one's best 2,000 articles inside the library file and shows that
  page only when it is provably the exact page. On a synthetic 1-million-article library: one-word searches 21 to
  25 ms instead of 180 to 725 ms (encrypted), `t5*` about 130 ms instead of 9.1 s (unencrypted). At 1 million
  articles the lists take about 47 MB for words and at most about 86 MB for starts, plus an index by article of
  about 50 to 100 MB; they are built when the computer is idle, and a deleted article leaves them at once.
- **A prefix only one word has** (row 1104): `harb*` is answered like that word, from the same lists: about 110 ms
  instead of 470 to 740 ms (synthetic, unencrypted, 1 million articles).
- **Full re-analysis** (row 1032): about 2.5 times faster (10,000 synthetic articles: 876 s to 343 s, identical
  results).
- **Start** (row 1076): the app answers in the browser while it opens your library and shows its progress.
- **Smaller speed-ups** (rows 1065, 1066).
- **Watches on broad searches** (rows 1138, 1146): a watch counts every matching article in its window, not only
  the first 20,000 matches, and "New since the watch last fired" counts only articles added since then; a watch over 5,000
  articles opens the 5,000 most recently added and says so. Affected: every release up to 0.6.0.
- **What a watch counts as new** (row 1248; stated limit): once a watch has fired, an article updated in place (a
  Wikipedia page, a law, a hazard or a statistics series that changed) is not counted as new, so a revision alone does
  not fire it again; before its first firing, after its query or filters are edited, or when it came from a merged
  backup, every match counts as new. The manual and a hover on that figure say so.
- **Counts drawn from a broad search** (rows 1139, 1142, 1144): the daily article counts drawn against a commodity's
  price (and the correlation computed from them), the framing comparison's total of matching articles and the Home
  card click check in Diagnostics now count every article the search matched, not only the best 20,000; before, they
  used the first 20,000 alone, with nothing saying so (the check's MISMATCH verdict for a broad search may change).
  Affected: 0.2.0 to 0.6.0, only for searches with more than 20,000 matches.
- **Exclusions and nested brackets** (rows 1121, 1122, 1124, 1198): exclusions inside brackets now apply ("(NOT a)
  climate", or "(-a) climate"), and a query whose OR alternative holds only exclusions ("climate OR NOT a") is refused
  with a reason in your language (a watch saved earlier with one stops firing until edited, and Watches says so); a
  search nested too deep is refused before it runs instead of failing, and a search is at most 2,000 characters.
  Affected: exclusions written with NOT and row 1198, every release up to 0.6.0; exclusions written with a minus sign,
  development builds only.
- **"At least" counts** (row 1143): source and language counts on the analysis window's filter chips, and the count
  of a window opened from a who, where or when value, are marked "at least" when only the most relevant matches were
  read, or some parts of a split library were not.
- **Per-source counts after collection** (row 1117): found through the date index instead of reading every article
  (it took 37 to 52 minutes on a large encrypted library); the counts are the same. Affected: 0.6.0.
- **Top lists inside library parts** (row 1105 A): searching a library split into parts (the faster import, still
  hidden) can use top lists in each part, and a page over every part stays exact, or the search ranks as before. On 1M
  synthetic articles (4 cores, warm), one-word searches took 86 to 199 ms against 380 to 1,690 ms, with the same
  results. Sealing a part of 333,000 articles takes about 30 seconds longer and the part grows by about 13 MB; a part
  sealed by this version cannot be opened by an older 0.7 build.

### Memory on large libraries

- **The convergence scan** behind the Home briefing and the alert strip (row 1113) keeps a compact list per place:
  on a synthetic 300,000-article library, 750 MiB to 112 MiB for the alert strip and 830 MiB to 295 MiB for the
  briefing, with the same results.
- **Helper processes end with the app** (row 1329; #2793): when the app was stopped abruptly while it re-analysed your
  library or an import, its helper processes stayed in memory, about 2 GB on a 4-core computer, until you restarted
  the computer, and each restart of the app added more. They now stop with it. After updating, restart the computer
  once if the app crashed before. Affected: 0.3.0 to 0.6.0.
- **Starting the app twice** (row 1336; #2793): a second start on the same address says that the app is already
  running, gives its address and stops. Before, it marked the running session as closed normally, so a later crash
  went unreported and, since 0.5.0, the database check after a crash was skipped. A start right after closing waits up
  to 50 seconds for the old one to finish. Affected: 0.2.0 to 0.6.0.
- **Imports with carried analysis** (row 1381; #2804): the merge step no longer slows down out of proportion as the
  backup grows: for 10,000 articles in 12 languages it took 81.5 s before and 18.6 s now (4 processors, an unencrypted
  synthetic library), with the same rows written.
- **Near-identical text** (row 1402; #2800): copies are found far more reliably. At the level the Latest list uses,
  our test joined 3 % of pairs with an overlap of 10 % and missed 11 % of pairs with an overlap of 90 %; now none of
  either. The overlap counts shared runs of five words, so a copy with one word in twenty changed is still usually not
  joined. Groups, copy counts and independent-path counts can change after the update. A lead pinned to the draft, a
  card in a saved bulletin and a collapse you applied are kept and marked. Affected: 0.2.0 to 0.6.0.
- **Publication times** (row 1406; #2799): a new article is stored with the publication time its page states in its
  publication tags or article data. Before, a date in the web address was used instead, at midnight, and could be the
  wrong day. An article that gives a day but no time is shown as a day, and no card, claim trail or source profile
  says which article of that day came first. Affected: 0.2.0 to 0.6.0.
- **Comparing versions on a law's reader page** (row 1376; #2794): the comparison stayed on "Loading…" for any law
  with a recorded change (0.5.0 and 0.6.0); it now works.
- **Memory handed back** (rows 1114, 1119): after a briefing or alert refresh, a bulk qualification run or a
  diagnostics archive, freed memory goes back to the system on Linux with glibc; memory snapshots name the route a
  request served, by its template only.
- **The background source check** (row 1111 follow-up): it reads one source's articles at a time instead of the list
  of every article in the library at once, which was one of the large memory spikes before the out-of-memory stops
  on a library of about 1.9 million articles. A source with more than 800 articles is now always sampled the same
  way, so its "site furniture" share can change once. Affected: 0.3.0 to 0.6.0 (not in the `v0.6.0` release
  commit; listed there as known).
- **The Sources report** (row 1112): the Sources quality report and the diagnostics audit read one source's articles
  at a time instead of every article at once, in the same order source qualification uses, so both draw the same
  sample. A source with more than 800 articles can draw a different sample once, which can shift other sources'
  furniture shares slightly once too. Affected: 0.2.0 to 0.6.0.
- **The source report in the diagnostics files** (row 1291): making `source-audit.json` held about a kilobyte for
  every article at once (more than 1 GB at 1.9 million articles); it now holds about 150 to 250 bytes per article,
  with the same results, and can take up to about three times as long on a small library. Affected: 0.2.0 to 0.6.0.
- **The whole-library source check** (row 1115): the check that decides which news sources are trustworthy enough to
  collect from held over a kilobyte for every article at once (more than 1 GB at 1.9 million articles); it now holds
  about 210 bytes per article, with the same results, and takes about one and a half times as long. Affected: 0.3.0 to
  0.6.0.
- **Quitting while the startup upkeep runs** (row 1285): the app now stops the upkeep between its steps and waits for
  it, up to 10 seconds, before it closes your library. In 0.2.0 to 0.6.0 this could end in an error after the app had
  already saved and closed its data. A step that cannot be stopped can use the whole 10 seconds.
- **Re-analysis workers** (row 1067) end with the app.

### Imports

- **Two watches with one name** (row 1408; #2803): a backup can be imported again when two of your watches have the
  same name. Before, the import and its preview stopped with "UNIQUE constraint failed: map_watches.old". Nothing was
  lost, and a backup you already have works. Affected: 0.3.0 to 0.6.0.
- **Imports wait instead of failing, in most cases** (row 1110): five background jobs pause at a safe point while an
  import runs and start again after it (indexing for Insights then, or when Insights next opens if other work is
  still running; the language detection with the next collection pass); the import waits for other writers and says
  what it waits for. Some work is still refused, naming the job: the summary and translation queue, the later backups
  of a group the Import queue commits together, and work that starts after a backup is unpacked. Stated limit: a
  single-file item of the Import queue, or one unpacked ahead, can still be refused after 30 s when one of the five
  paused jobs has not yet reached its safe point (row 1219).
- **Keep analysis where a sample matches** (row 1085): a new import option, off unless ticked, re-analyses up to 300
  random articles per language from a backup made by another version and keeps that language's analysis where every
  one matches, marking each article (likely under 1% differing, 95% confidence). On a synthetic 20,000-article backup
  in 8 languages: 142 s instead of about 340 s.
- **Faster import into library parts — groundwork, switched off** (rows 1081 to 1084, 1088 to 1092, 1109): the
  import, encryption, search order and file exports for a library stored in parts are built and tested, and nothing
  switches them on in this release. A library in one file, which is every library today, is unchanged.
- **Feeds** (row 1049): an article that failed to save is asked for again at the next pass. **Hazard feeds** (row
  1051): a failed feed keeps its earlier events and Home says which feed failed.
- **A wrong passphrase leaves one backup out, not the batch** (row 1231): when several backups are imported at once,
  one whose passphrase does not open it is left out and named with the reason, nothing of it is read past its first
  volume, and the import ends "Import finished, some backups left out". Affected: every version with the import
  queue, up to 0.6.0.
- **Backups an import left out stay named** (rows 1246, 1232, 1250): while an import runs, the task manager counts the
  backups it left out because the passphrase does not open them or could not be checked; afterwards Settings, Import
  history lists them as their own entry, with the reason, anything left out with them and a short report, which the
  backup export carries; the Diagnostics and Field data files count them and never name them.

### Interface, accessibility and languages

- **Top bar** (rows 1038, 1128, 1129, 1131): above 600 px nothing moves when collection starts or an import runs;
  the activity chip keeps a fixed place and shows its whole status on hover. Between about 1100 and 1240 px the
  top bar now takes two rows; on phones a hidden chip or import pill no longer makes it taller.
- **Keyboard and screen readers** (rows 1041, 1042, 1071): calendar cells, cards, rows and pills open with the
  keyboard; every dialog has a name; the Leads carousel no longer announces every slide and stops turning when
  reduced motion is set.
- **Contrast and colour** (rows 1043, 1044). **Languages** (rows 1039, 1040, 1045, 1069, 1070, 1127): labels, Lead
  titles, country names, counts, times of day and refusals that showed in English now follow your language.
- **Stored text stays as stored in the reader** (row 1469; #2755): in any language but English, the article reader
  replaced a keyword, title, source or author that equals one of the app's own words with its translation. The stored
  articles were never changed. **Maps and laws, said plainly** (row 1409; #2755): the app and the manual now say that
  downloading a map extract does not add it to the map by itself, and that the law screen follows a chosen set of
  documents, not all the laws of a country.
- **Documents** (rows 1056, 1058 to 1061, 1075): the manual, README and quick start match the app.
- **Refusals in your language** (rows 1217, 1209): the refusal of an action sent without the app's own token, the
  answers of the page shown while the app waits for its data drive, and the last restore refusals that showed in
  English (a backup holding a trigger, view, generated column or virtual table the app does not make, a definition of
  an unknown kind, a backup copy that could not be prepared, a staged copy open elsewhere) now show in your language.

### Also in this build: early 0.8 work

- **Conflict events** (row 1149): one consented click downloads UCDP's GED or Candidate release (CC BY 4.0) from
  ucdp.uu.se, or you import a file you downloaded yourself; the source, version and licence stay with the events.
- **Conflict events in a country's dossier** (rows 1150 to 1152, 1186): a country's dossier has a Conflict events tab
  listing the UCDP events held for that country, GED (final) and Candidate (preliminary) apart and never added
  together, each with its version, load day and licence line; deaths are shown as a range, with the events left out of
  the sums counted beside them, never read as 0. The task manager's System tab (K13) counts the datasets with a release
  loaded and shows GED and Candidate events apart; Settings, Diagnostics shows the block's load date beside its bar;
  each release's version and load day, beside its last attempt, are in the diagnostics bundle. A held release can be
  removed from Settings, Advanced, Conflict events, after a confirm that names
  it and its event count; nothing is removed in the background, and a fetch or import says when it would replace the
  release held. A restore's report names each reason it noted for conflict events it left behind, once each, instead
  of only the last. Stated limits: the counts are reports coded by one project, not a full count; a backup taken
  before a removal still carries the release.
- **Dossier evidence bundles verify** (rows 1263, 1264): a signed evidence bundle is now signed with its country codes
  in the form the app sends them, so a dossier whose places carry a country code verifies; a bundle saved from 0.6.0
  that fails only for that reason is named as that known fault, not as altered, and still does not verify. Custody
  entries recorded from 0.7.0 on are signed the same way; one recorded earlier with a country code in its metadata
  (only possible through the custody API) still fails once exported, with the plain verdict. The dossier's Conflict
  events tab shows GED and Candidate each with its own count, never their sum, on the page and in the signed file.
- **The user manual** (row 1165) describes the 0.7 changes, in all 12 languages; the 0.8 gate records the map, law
  and Wikipedia reach (row 1164); a design note plans published polls (row 1166); pull requests carry a gates table
  that a check reads (row 1182).
- **Measures beside their bars** (rows 1156, 1157): Settings, Diagnostics shows each measure the app keeps beside the
  target or bar it is judged against, with the method on hover; a bar still to be set from real runs reads "no bar set
  yet", and a value no run has recorded reads "not measured yet". The keyword-translation measure (K6) still shows how
  many terms its last run counted when that run gave no value, and comparing two saved snapshots lists any bar that
  moved, apart from the measures' own changes (row 1183 and follow-up).

### Fixed in 0.6.0, not repeated here

The fixes for rows 1005, 1017, 1018, 1020, 1111 (Home trends memory), 1178, 1188 and 1197 were picked onto the
`v0.6.0` release line before its tag, so they are listed in the 0.6.0 section below; their 0.7 lines say "fixed in
0.6.0" (row 1197 has no 0.7 line).

### Open at this release

The gate's operator rows (A: patents precondition, live medical fetch; B: second and third country, frame budget
on the reference machine; C: live source checks and one regional law end to end).

## 0.6.0 — elections and climate, plus breadth (the `0.6` cycle, version set 2026-12-10)

The `0.6` cycle adds the published records a reader checks a story against, fetched without any key and only
when you ask: six climate datasets and an elections calendar. It widens three living sources: OpenStreetMap
maps that follow the daily change files, law coverage stated country by country, and Wikipedia coverage per
edition with located data on the map. Its second half, again, followed field reports from large instances:
importing many backups into a library past a million articles, and the restore, erase and uninstall paths, many
of them on Windows. No `0.5.1` was tagged, so every fix merged after `v0.5.0` ships in this release.

**What this release does not claim.** Rows A to D of the gate,
[`docs/product/RELEASE_0.6_GATE.md`](product/RELEASE_0.6_GATE.md), are built and tested on fixtures, and row E is
closed (`R721`); nothing in rows A to D has been run against the real hosts. What only a real install or a networked
run can supply is listed as named `0.6.1` open items in the gate's §1c (`R952`): the six climate fetches from the real
hosts, the elections snapshot, the statistics directory's news pages confirmed by a person, a real day-over-day
OpenStreetMap change and its cost, a real treaty in six languages, the EuroVoc topic measurement, the law seed list
checked live, the twelve-edition Wikipedia report, and a person's click-through of each surface. The elections
coverage report counts 122 of the 140 floor countries with no entry on the curated list. The OpenStreetMap
replication layout was written from memory, not from the mirror's documentation, and tested only on a fixture mirror. The translated Help
and interface text is written by AI and says so. **The two per-release checks ran on the flip's code (`10d76dbe5`,
2026-12-10), in a sandbox:** the no-telemetry claim was re-checked (the socket-importer ratchet and the airplane
socket guard pass, 84 tests; since 0.5.0 the only modules added to its allowlist, `src/llm/loopback.py` and
`src/tui/panel.py`, reach this computer only), and the encrypted
click-through walked two seeded encrypted states in through the real unlock screen, each measured encrypted at rest
before and after; 173 of 176 coverage rows verified, the other 3 blocked for want of a local AI backend or an import
fixture, as at 0.5.0, and nothing it found was caused by encryption. The release notes generated from `docs/ledger/shipped.csv` carry
the per-item PR numbers; the per-item lines this section is drawn from are in
`docs/process/release-notes-0.6.0-lines.md`.

### Known in this release

- **How to read this list after 0.7.0** (added after the release): this is the list as published with 0.6.0. Where it
  says a fix is planned for 0.7.0, the 0.7.0 section above says whether it came. The 0.7.0 section's "Security and
  privacy" list names the security faults fixed in 0.7.0, with the versions they affect where known; this list repeats
  only some of them.
- **Hostile PDFs can still use a lot of memory** (rows 1275, 1276): every pypdf before 7.2.0 has an advisory
  (CVE-2026-150312, GHSA-vxwm-8m4v-3m2w), and a related flaw remained until pypdf 7.3.1: a deliberately malformed PDF
  can make the app use a very large amount of memory, for a long time, while it reads the PDF's text (in one test on
  one machine, a 24 KB file used about 290 MB and took 13 seconds, and a 70 KB file used about 870 MB). It reaches the
  app through PDFs you import, through PDF pages of the laws you track, which are fetched from third-party servers
  without a click for each page, and, in this release, through the four IPCC summary PDFs fetched when you click. It
  is in 0.2.0 and 0.3.0 when the optional [pdf] extra is installed, and in 0.4.0 and 0.5.0. This release requires
  pypdf 7.4.2, which fixes the case the advisory describes; a crafted PDF can still make the app use a lot of memory
  and time in other ways, which 0.7.0 is planned to bound further (row 1276). Until then, import PDFs only from
  sources you trust, and pause tracking of law sources you do not trust; stop the job or the app if it slows sharply.
- **A Pillow advisory** (row 1242): Pillow 13.0.0, which this release ships, has an advisory (GHSA-rr9w-vmjp-9cg9) for
  a crash in its ImageMath divide and modulo, with no fixed Pillow yet. The app and the libraries it installs to run
  never use ImageMath, so the app is not affected; the dependency audit ignores this one advisory until 2027-01-21,
  when it is checked again.
- **Watches on very broad searches** (row 1138): a watch whose search matches more than 20,000 articles can count
  too few new matches, or never fire, when its recent matches rank outside the best 20,000. This is in 0.2.0 to
  0.6.0, and a fix is planned for a later release. Until then, narrow a broad watch so that it matches fewer than 20,000 articles.
- **Evidence bundles and methods appendices from large searches** (rows 1135, 1136): a signed evidence bundle or a
  methods appendix made from a search with more than 20,000 matches holds only the 20,000 best matches, and the
  appendix's "Articles selected" counts only those. This is in 0.2.0 to 0.6.0, and a fix is planned for a later release. Until
  then, keep the search under 20,000 matches, and make any such bundle or appendix again once the fix is released.
- **Exports from a filtered analysis window** (row 1180): an export or an appendix made from a filtered analysis
  window holds the whole query, every source, language and date, not just the filtered view. Fixed in 0.7.0.
- **Evidence bundles and methods appendices from a search, in other languages** (row 1222; added after the release
  commit): a methods appendix or evidence bundle made from a search reads the query's words literally, while Search
  also adds forms in other languages, so the file can hold fewer articles than Search listed. This is in 0.4.0 to
  0.6.0. Fixed in 0.7.0.
- **Backups marked Verified** (row 1031; added after the release commit): in 0.4.0, 0.5.0 and 0.6.0 a backup marked
  Verified may have been re-read from this computer's own cache, so a drive that stored different bytes might not
  show; parity and the checksums a restore reads still check the drive. 0.7 says Written and re-read where it cannot
  read past the cache.
- **Search text in a local log** (row 1237; added after the release commit): searches and exports write the search
  text into the local log file `audit/api.log` (fixed in 0.7.0, which also removes past lines). This is in 0.2.0 to
  0.6.0.
- **Typed text in the other local logs** (row 1241; added after the release commit): the app's other logs write what
  you type or choose: source searches, discovery topics, group and source names, tag patterns, tags and metadata
  (`audit/source_management_api.log`, `audit/source_manager.log`), the discovery topic and the addresses it found
  (`audit/duckduckgo.log`), the words of errors over text sent to the keyword tools (`audit/api.keyword.log`,
  `audit/api.log`), and a tracked Wikipedia page's title and the data folder's path (`audit/api.log`). They stay in the
  old logs until the update that fixes it (0.7.1), which rewrites past lines without them. This is in 0.2.0 to 0.6.0.
- **Offline checkers misled on screen** (rows 1227, 1228; added after the release commit): the offline checkers can be
  misled on screen by a crafted bundle. In 0.2.0 to 0.6.0 (`scripts/verify_custody.py`, `scripts/verify_evidence.py`)
  and in 0.5.0 and 0.6.0 (`scripts/verify_claim_trail.py`), a crafted bundle can make the output show a line that
  reads "VERIFIED : True", even above the real verdict. The exit code still gave the checker's own result: 0 means
  verified (for `scripts/verify_custody.py`, 3 and 4 also mean verified, with a stated weakness), and any other code
  means not verified. Fixed in 0.7.0 (#2763 and row 1214): every checker prints bundle text escaped, and cut or
  wrapped with an indent, shows the keys the signature was checked with, and ends every check of a bundle with a
  RESULT line built from its exit code alone.
- **Dossier evidence bundles that fail their own check** (row 1263; added after the release commit): a dossier
  evidence bundle whose places carry a country code fails its own signature check ("manifest altered"), although
  nothing was altered; the bundle is not evidence of tampering by itself; re-export and verify on 0.7.0. Fixed in
  0.7.0 (row 1263).
- **Other security faults found later** (added after the release commit): the 0.7.0 section's "Security and privacy"
  list names the security faults fixed in 0.7.0, with the versions they affect where known; this list repeats only
  some of them.
- **Memory during the background source check** (row 1111 follow-up): on a very large library, the background check that
  qualifies sources can still use a lot of memory, because it loads the list of every article of every source it
  checks at once. This is in 0.3.0 to 0.6.0, and a fix is planned for a later release.
- **The command-line and icon uninstall can still cross into another disk** (row 1301): `./install.sh --uninstall`,
  which the desktop uninstall icon runs on Linux and macOS, and `install.ps1 -Uninstall` on Windows remove the
  virtualenv and the app folder without the app's checks, so a folder or a disk mounted or linked inside them is
  deleted too. Before uninstalling that way, unmount or remove anything mounted or linked inside those folders, or use
  the in-app uninstall in Settings (which before 0.6.0 crosses into other disks too, so there unmount first in every
  case). On 0.2.0 to 0.5.0, never choose Full, or "Also delete the app folder" under Customize, if your data is
  anywhere inside the app folder (by default its `data` folder): it is deleted too, although the app says it is kept.
  Choose Minimal, or first close the app, copy the whole data folder elsewhere, and start the app again to uninstall.
- **The script uninstall can miss the data folder you chose** (row 1333): Until 0.7.0, uninstall only from inside the
  app, not with `./install.sh --uninstall`, `install.ps1 -Uninstall` or the uninstall icon. On 0.2.0 to 0.5.0, never
  choose Full, or "Also delete the app folder" under Customize, if your data is anywhere inside the app folder (by
  default its `data` folder): it is deleted too, although the app says it is kept. Choose Minimal, or first close the
  app, copy the whole data folder elsewhere, and start the app again to uninstall. `./install.sh --uninstall`, and the
  uninstall icon that runs it, does not look for your data in the folder you chose (from 0.4.0 on the first-launch
  page, or with OO_DATA_DIR when you installed). If you answer yes to deleting your data, it deletes the app folder's
  own `data` folder and says "Deleted data directory", while your library and signing keys are still in the folder you
  chose. On Windows, `install.ps1 -Uninstall` looks only in the app folder's `data` folder, so data put elsewhere with
  OO_DATA_DIR stays there. To delete your data, open the folder you chose (the `oo.env` file in the app folder names
  it on Linux and macOS), move out anything of yours, then delete it; or use the app's own uninstall in Secure mode
  first, which before 0.6.0 deletes everything in that folder, your own files too. Affected: 0.2.0 to 0.6.0 (Windows:
  0.3.0 to 0.6.0). A fix is planned for 0.7.0.
- **The script uninstall can delete your own files** (row 1324): `./install.sh --uninstall`, and the uninstall icon
  that runs it, can delete your own files: if OO_DATA_DIR is set when it runs and names a folder that also holds files
  of yours, answering yes twice to deleting the data deletes the whole folder, not only the app's files. Answer no
  there if the folder it names holds anything of yours. The app's own uninstall in Secure mode removes only the app's
  files from such a folder in 0.6.0; before 0.6.0 it deletes everything there, your own files too. Affected: 0.2.0 to
  0.6.0. A fix is planned for 0.7.0.
- **`install.ps1 -Uninstall -Yes` deletes your library without asking** (row 1325): On Windows, `install.ps1
  -Uninstall -Yes` deletes the app folder's `data` folder, your library and signing keys included, without asking. To
  keep your data, run it without `-Yes`. Affected: 0.3.0 to 0.6.0. A fix is planned for 0.7.0.
- **The panic wipe can delete files outside the data folder** (row 1326): The panic wipe can delete files outside the
  data folder: if a folder is mounted inside the data folder (on Linux, a bind mount), the wipe goes into it and
  deletes the files at their real place. Up to 0.5.0 it also goes into another disk mounted there; 0.6.0 keeps another
  disk but not a folder of the same disk. Before a panic wipe, unmount anything mounted inside the data folder.
  Affected: 0.2.0 to 0.6.0. A fix is planned for 0.7.0.
- **The release run can turn airplane mode off** (row 1410): The release run (Settings, Diagnostics) goes online after
  its backup and test restores, possibly hours after you start it, and turns airplane mode off if you turned it on in
  the meantime. If you start the release run, do not rely on airplane mode until it has finished; press Cancel to stop
  the run first. Affected: 0.4.0 to 0.6.0. A fix is planned for 0.7.0.
- **A panic wipe can leave the data folder behind** (row 1352): After a panic wipe, the data folder can still be
  there. When your data is in the default place (the app folder's own `data` folder, or the app's folder in your home
  folder), the wipe erases the library and the keys but usually leaves the folder, says it is not the app's own, and
  leaves a Hugging Face sign-in token in `cache/huggingface` if you saved one. After a panic wipe, check that the data
  folder is gone, delete what is left by hand, and revoke the token in your Hugging Face account. Affected: 0.6.0. A
  fix is planned for 0.7.0.
- **The Windows script uninstall also removes the Python it installed** (row 1334): On Windows, `install.ps1
  -Uninstall` also removes, without asking, the Python the installer downloaded for your account
  (Open-Omniscience\python-x64 in your local app data). If another copy of the app uses it, that copy stops working
  until you run its installer again. Affected: 0.3.0 to 0.6.0. A fix is planned for 0.7.0.
- **A Secure uninstall on Windows can leave your data without saying so on screen** (row 1323): On Windows, a Secure
  uninstall can leave your data in place without telling you on screen, in one narrow case: the app runs on Python
  3.12 or later, and the uninstall has to finish with an older Python on the computer. It then refuses the erase, and
  only the file `.open-omniscience-uninstall.log` in your home folder says so. After a Secure uninstall on Windows,
  read that file: if it says the erase may be incomplete, delete the data folder by hand. This comes from reading the
  code, not from a test. Affected: 0.6.0. A fix is planned for 0.8.
- **PDF pages left out without a notice** (row 1311): a page that is only an image, inside a PDF that also has text,
  is skipped without a notice, wherever the app reads PDFs (files you import, laws you track, the IPCC summaries).
  When a scanned PDF you import is read with the optional OCR extra, only its first 50 pages are read by default
  (`OO_PDF_OCR_MAX_PAGES`), and a page that fails is skipped; neither is reported. In this release a page whose text
  cannot be read is also skipped without a notice in an ordinary PDF; 0.7.0 is planned to refuse such a PDF as a whole
  and say why (row 1276). Notices are planned for 0.8. Until then, compare a long or mixed PDF with its original. This
  is in 0.2.0 to 0.6.0 (the IPCC summaries since 0.6.0).
- **Custody records and annotations after a restore on a new machine** (rows 1304, 1307): a restore places a signing
  key only when the backup holds both halves of its pair. The custody key has only one half unless post-quantum
  signing was turned on with the optional library installed (it is off by default); the annotation key has only one
  half if it was made without that library. Such a key is not placed and stays in the backup, so on a new machine old
  custody records or old annotations read as signed by another installation. For custody records it is a false alarm,
  never a false pass.
- **Custody chain names in a backup** (row 1306): a backup can give its custody chains any name it likes; the name
  proves nothing about who signed them.
- **Changing the fetch mode while collection runs** (row 1349): turn on protected mode before starting collection, or
  stop collection first. A change of the fetch mode takes effect when collection next starts. Cancel running downloads
  before you switch. In 0.2.0 and 0.3.0, adding a web address, market imports and natural-hazard fetches may ignore
  protected mode, on an encrypted library even after a restart; in 0.2.0 to 0.4.0 the same goes for checking Wikipedia
  pages by hand. Update, or use airplane mode. This is in 0.2.0 to 0.6.0. A fix is planned for 0.7.0.
- **A crafted feed can freeze the app** (row 1339): 0.2.0 to 0.6.0: a crafted feed can make the app stop responding
  for a long time. Nothing is lost or sent; close and restart the app. A fix is planned for 0.7.0.
- **Checking an untrusted image can start another program** (row 1340): 0.2.0 to 0.6.0: checking an image from someone
  you do not trust can hand it to another program on computers that have Ghostscript installed. A fix is planned for
  0.7.0.
- **Annotations restored from a backup** (rows 1342, 1343): Treat the author shown for an annotation restored from a
  backup as unverified, and if you restored a backup that was not yours, do not export annotations from that
  installation until 0.8.
- **Two watches with the same name stop an import** (row 1507): A backup cannot be imported when two watches have the
  same name, in the backup or in the library receiving it. The app has no way to rename a watch: in that library, note
  one watch's settings, delete it (its history goes too), then add it again under another name (and make the backup
  again if the pair is in the backup). Nothing is lost: the import stops before it changes anything. This is in 0.3.0
  to 0.6.0. A fix is planned for 0.7.0.
- **A crafted backup can carry wrong article hashes** (row 1313): after you restore a backup made to mislead, the
  methods appendix can print a wrong "Content SHA-256", and a genuine text can be skipped as already stored (0.2.0
  on). "Record them, marked late" in the custody log can then sign a wrong hash (0.4.0 on). No verification passes
  falsely. Restore only backups you trust.
- **A dossier's signed file can be newer than its review** (row 1319): when the signed evidence file of an item's
  dossier is saved, only the number of its articles (and of those left out) is compared with the review. If the
  dossier's own names, totals or places change between the review and the save, the file holds the newer ones. Nor
  does the save notice a signing key that was replaced since the review (row 1332): the message after saving shows the
  key that signed. Compare the file with the dossier page, and the key with the review, after saving. Affected: 0.6.0
  only.
- **Evidence bundles and methods appendices from a search, in other languages** (row 1222): in 0.4.0 to 0.6.0, a
  methods appendix or evidence bundle made from a search reads the query's words literally, while Search also adds
  forms in other languages, so the file can hold fewer articles than Search listed. A fix is planned for 0.7.0.
- **Backups marked Verified** (row 1031): in 0.4.0, 0.5.0 and 0.6.0 a backup marked Verified may have been re-read
  from this computer's own cache, so a drive that stored different bytes might not show; parity and the checksums a
  restore reads still check the drive. 0.7.0 is planned to say Written and re-read where it cannot read past the
  cache.
- **The "Show" choice in an analysis's article list** (row 1350): in the list of articles of an analysis, the "Show"
  choice did not always do what it says: "Cited sources" did not narrow a search at all and showed every article, and
  "Web articles" also listed cited, legal and (from 0.3.0) natural-hazard sources. The number of articles given for
  that list was wrong in the same way; the other views of the analysis were not affected. This affects 0.2.0 to 0.6.0.
- **Key file left by an interrupted export** (row 1331): An interrupted export could leave the signing key file and
  your annotations unencrypted in a hidden folder on the backup drive. If an export was interrupted and none is
  running, look in the export's dated folder for a hidden folder whose name starts with `.bak-build-` and delete it.
  This is in 0.2.0 to 0.6.0.
- **Airplane mode after pressing Update** (row 1411): If you switch airplane mode on after pressing Update, the update
  still downloads once the app closes. This is in 0.6.0, the first version with the Update button.
- **Publication times lost on some pages** (row 1406): an article whose web address contains a full date (such as
  /2026/12/20/) is stored with that date at 00:00 UTC, even when its page states the exact time. The stored time can
  be from about 14 hours late to 36 hours early, and where the date in the address is not the publication day, the
  article is filed under the wrong day. A page that gives its time only in JSON-LD or a `<time>` element also loses
  the time and keeps the day. "Who was first" statements (the echoed-story card, a source's novelty, a claim's
  timeline) can therefore name the wrong outlet: do not rely on them for articles of the same day. In 0.2.0 to 0.5.0
  the publication time of every web article is 00:00.
- **Near-identical text is misjudged** (row 1402): The app can say that articles carry near-identical text when they
  share only a passage, and can miss real copies. In our test at the level the Latest list uses, it joined 3 % of
  pairs with an overlap of 10 % and 32 % of pairs with an overlap of 50 %, and missed 11 % of pairs with an overlap of
  90 % (the overlap counts shared runs of five words). This affects: how the Latest list folds copies ("also reported
  by N more"); the Home cards Echo chamber, One story N outlets, Lonely signal, Recycled claim, Disputed chronology,
  Copypasta and Model legislation, with any copy of them pinned to a draft or saved in a bulletin; the
  source-integrity desk, story prominence and the coordination line of a source profile; the near-identical groups in
  Explore; near-identical laws; and, in 0.5.0 and 0.6.0, the number of independent paths in Claims, including in a
  signed trail bundle. The "sharing host X" words on the Echo chamber card and the desk are also wrong: X is one
  member's own website, not a shared one. Until you have the fix, open the articles before you rely on any of these.
  The "near-identical copies" note at the top of an article you open is affected in 0.2.0 to 0.5.0 and not in 0.6.0,
  which compares the texts exactly. Present in 0.2.0 to 0.6.0.
- **The first-run guide goes online without the list of sites** (row 1404): On a first run, the guide's last step, "Go
  online & start collecting", goes online with one click without listing the sites the app will contact or saying
  whether they see your address. It lists only this computer's local network addresses. The airplane button's own
  question shows the full list: to read it first, choose "Stay offline" in the guide, then press the airplane button.
  This step is in 0.2.0 to 0.6.0; the button's full list exists from 0.4.0. Nothing is contacted before the click. A
  fix is planned for 0.7.0.
- **A saved proxy password that never worked**: If you ever saved a proxy address with a password that never worked,
  change that password if you have shared a diagnostics file since. This is in 0.2.0 to 0.6.0.
- **Importing a large analysed backup is slow** (row 1381): Importing a backup that carries its own analysis takes
  longer than it should, and more so the larger the backup: on synthetic unencrypted data, 30,000 articles took about
  14 minutes where a corrected version takes about 2. The imported data is not affected. The fix is planned for 0.7.0.
  Affected: 0.6.0; 0.4.0 and 0.5.0 have a smaller form, which grows with the number of acronyms and names in the
  backup.
- **Prepared pages can freeze or close the app** (rows 1387 to 1389): A specially prepared web page, article or
  Wikipedia page can make the app stop answering for a while, or run out of memory and close. No stored data is lost.
  If it happens, start the app again. A fix is planned for a later version. Affected: 0.5.0 and 0.6.0 were checked;
  earlier versions may be affected too.
- **A press can be lost if the page closes at once** (row 1491): If you press airplane mode or confirm the emergency
  wipe and close the page or the browser at that very moment while the app is busy, the press can be lost: the app
  stays online, or nothing is erased. The airplane button changes at once, before the app has confirmed it. Keep the
  page open until the message "Offline — every new network request is refused" appears, or until the result of the
  wipe is shown. Stop collection is not affected. Affected: 0.2.0 to 0.6.0.
- **Closing the app during an emergency wipe** (row 1358): An emergency wipe that takes longer than 30 seconds is cut
  short if the app is closed meanwhile with the power button, or by logging out. Files can then be left, and a library
  that is not encrypted can be left readable. Let the wipe finish before you close the app. Affected: 0.4.0 to 0.6.0.
- **Temporary mode can leave its folder** (row 1392): `--ephemeral` keeps its data in a temporary folder, which is on
  disk on most computers, not only in memory, and deletes it when you stop the app with Ctrl-C. Closing the terminal
  window, or ending the launcher another way, leaves the folder behind (its name starts with oo-ephemeral-). Stop it
  with Ctrl-C. Affected: 0.2.0 to 0.6.0.
- **Unencrypted copies left after encrypting a library** (rows 1390, 1497): If you encrypted a library that already
  had content, look in its data folder for older unencrypted copies: files named `pre-encrypt-….db` and
  `pre-restore-….db`, and, if the library was repaired or rebuilt before you encrypted it,
  `open_omniscience.damaged-….db` and `open_omniscience.pre-rebuild-….db` (delete those two only once your library
  opens and works). In this release the encryption panel's "Every store is encrypted" says too much: it covers the
  app's own stores, not these copies, and it does not mention the `pre-restore` ones. Delete a `pre-encrypt` file only
  when the panel shows the store it is a copy of as encrypted; its name ends with that store's file name,
  `open_omniscience.db` for your library. If an attempt to encrypt reported a failure, keep the file that attempt
  made. Keep every `pre-restore` file made since the last import that completed and whose check found no problem; you
  can delete the older ones. The app itself removes older `pre-restore` files, so copy one elsewhere if you may need
  it. Do not delete `anchors.db` or the `keys` folder: the app uses them, and they can also be unencrypted. The files
  are left in 0.2.0 to 0.6.0.
- **The Full uninstall can delete a library placed in the app folder by hand** (row 1506): If you set `DATABASE_URL`
  by hand so that your library is inside the app folder but outside its `data` folder, do not use the Full uninstall,
  or Customize with "Also delete the app folder": they delete the library with the app folder, although the page says
  your data is kept. If you put the library inside the app's `.venv` folder, every uninstall mode deletes it. Before
  you uninstall, close the app, move the library file and the `-wal` and `-shm` files beside it out of the app folder,
  and set `DATABASE_URL` to the new place. The installer never sets this, so most people are not concerned. Affected:
  0.2.0 to 0.6.0 (before 0.6.0, from reading the code).
- **A library kept elsewhere by hand after a Secure uninstall** (row 1499): If you set `DATABASE_URL` by hand so that
  your library is outside the data folder, the Secure uninstall does not erase it, and neither the page nor the
  uninstall log mentions it. The library file stays on the disk; if it is inside the app folder, it is deleted with
  that folder but not overwritten first (see row 1506). The panic wipe (Settings) does delete it; a library that is
  not encrypted is overwritten in full only from 0.6.0, and not on Windows. The installer never sets this, so most
  people are not concerned. Affected: 0.2.0 to 0.6.0.
- **A data folder set without a full path after a Secure uninstall** (row 1391): If you set `OO_DATA_DIR` by hand
  without a full path, the Secure uninstall does not erase your data folder, and the uninstall log does not say so. In
  0.2.0 to 0.5.0 it can instead erase a folder of the same name in your home folder. Give it a full path, starting
  with `/` or a drive letter, before you uninstall. The installer always writes a full path. Affected: 0.2.0 to 0.6.0.
- **What the files made to be sent can hold** (row 1234): The files made to be sent (the diagnostics archive, the
  files the "Field data" button saves, the Bulletin preview report) can hold the names and search text of your saved
  watches, the keyword themes you made, newsletter senders and subjects, and folder paths with your computer's user
  name. Check every one of these files before sharing it. Affected: 0.2.0 to 0.6.0 (the Bulletin preview from 0.3.0,
  the "Field data" files in 0.6.0).
- **An import can change settings you never saved** (row 1487): Importing a backup can change settings you never saved
  yourself: network and proxy settings, topic discovery, custody anchoring, automatic collection, AI settings and
  preferences. This can happen even when the import ends with an error. Turn airplane mode on before you import a
  backup, above all one someone else made, and keep it on until you have checked Settings, Safety and Custody.
  Affected: 0.2.0 to 0.6.0.
- **The wipe command in a terminal** (row 1403): Use the emergency wipe inside the app; on installs with a custom data
  folder the terminal command `open-omniscience panic` may not erase the library, and can report success. Affected:
  0.2.0 to 0.6.0.
- **Folders on a network drive**: Opening a folder on a network drive makes your computer connect to it, even in
  airplane mode.
- **Search text in a local log** (row 1237): searches and exports write the search text into the local log file
  `audit/api.log` in the app's own folder, which is not encrypted, with up to five older copies beside it (`api.log.1`
  to `api.log.5`). Other logs in that `audit` folder can hold words you typed in the sources list or in topic
  discovery. A panic wipe does not remove any of them. To remove them, close the app and delete the log files in the
  `audit` folder. A fix that also removes past lines is planned for 0.7.0. This is in 0.2.0 to 0.6.0.
- **Offline checkers misled on screen** (rows 1227, 1228): the offline checkers can be misled on screen by a crafted
  bundle. In 0.2.0 to 0.6.0 (`scripts/verify_custody.py`, `scripts/verify_evidence.py`) and in 0.5.0 and 0.6.0
  (`scripts/verify_claim_trail.py`), a crafted bundle can make the output show a line that reads "VERIFIED : True",
  even above the real verdict. The exit code still gave the checker's own result: 0 means verified (for
  `scripts/verify_custody.py`, 3 and 4 also mean verified, with a stated weakness), and any other code means not
  verified. A fix is planned for 0.7.0. Until then, trust the exit code, not the text on screen. Exit code 0 does not
  say who made the bundle: compare the signer's key with the one you got from that person another way.
- **An error after quitting** (row 1285): 0.2.0 to 0.6.0: quitting while the startup upkeep was still running could
  end the app with an error after its clean shutdown (the app's error window; on macOS, 'Python quit unexpectedly').
  The error came after the app had saved and closed its data; no data loss from it is known. A fix is planned for
  0.7.0.
- **Dossier evidence bundles that fail their own check** (row 1263): a dossier evidence bundle whose places carry a
  country code fails its own signature check ("manifest altered"), although nothing was altered; the bundle is not
  evidence of tampering by itself. This is in 0.6.0 only. A fix is planned for 0.7.0; export the bundle again there.

### Updating from 0.5.0

- After updating from 0.5.0, the articles you already have keep the analysis 0.5.0 gave them (keywords, dates,
  places and sentiment), and new articles get 0.6.0's, which differs; the app does not re-analyse older articles by
  itself. Home and Diagnostics say so, with the number of articles still on the earlier analysis, so that keyword
  and sentiment counts may mix both (#2672). Articles analysed before 0.4.0, which kept no record of their analysis,
  and articles only partly analysed again since are not in that number, and the notice says so. In Diagnostics,
  "Analyse every article again" re-analyses every article (keywords, dates, places and sentiment) in the background,
  only when you press it; on Home the notice can be dismissed. Diagnostics → "Clean up keywords (re-index, then
  prune)" re-analyses only the keywords and removes keywords left with no mentions (on a large library this takes a
  long time; while a backup import runs, it waits and then continues). A backup made by 0.5.0 that you restore into
  0.6.0 has its articles analysed again rather than carried over. Changes that need another full re-analysis are
  held for one later update after 0.6.0.
- Installing the release wheel with a plain pip install picks up the newest text-analysis libraries, which are not
  the versions we test, so keyword extraction can differ. A backup moved between two installs whose libraries
  differ has its articles analysed again rather than carried over. A later release will line the installs up.

### Security

- **Update before you collect again, above all if you use protected mode** (row 1328): in versions 0.2.0 to 0.5.0, a
  feed on a hostile or tampered website could make the app read a file on your computer, stop working, or contact
  another address directly, outside the Tor or proxy connection you had set. We know of no case where this was used.
  Until you update, turn on airplane mode or stop collecting. Fixed in this version.
- **Names looked up outside the proxy** (row 1327): in 0.2.0 to 0.5.0, website names could be looked up over your own
  connection, outside the proxy, even in protected mode: in 0.2.0 with any proxy, and from 0.3.0 with one typed as
  socks5://, socks4:// or http://. In protected mode the app now leaves every website name to the proxy. Until you
  update: in 0.2.0 to 0.4.0, use airplane mode; in 0.5.0, for Tor, type socks5h://127.0.0.1:9050. Fixed in this
  version.
- **A proxy that needs a password** (row 1327 follow-up): if you are on 0.2.0 to 0.5.0 and your proxy needs a user
  name and password, use airplane mode until you update, then change that proxy password, because others may have seen
  it. Fixed in this version.
- **Who an imported annotation is from** (row 1316): imported annotation records are read more strictly. In 0.2.0 to
  0.5.0, treat who an imported annotation says it is from as unverified until you update. After updating, look at your
  imported authors in the annotations panel, which now shows each one with their whole key, and remove any you do not
  know. Fixed in this version.
- **Restoring a backup someone else made, or one that was altered** (#2541): in 0.3.0, 0.4.0 and 0.5.0 such a backup
  could place a file that runs code the next time the optional vLLM server starts or is installed, and more broadly
  could write files into your data folder under names the app did not expect and add lines to existing files
  (shown end to end with a self-signed backup on a development build). Affects 0.2.0 to 0.5.0; backups you made
  yourself are not affected. 0.6 restores only the files it expects and lists anything else as not restored, and
  Settings → Data & backup can look for signs that an earlier restore wrote such files (a clean result does not
  prove the folder clean) (#2547).
- **Model files in a backup** (#2543): a restore now puts back only Hugging Face model files in formats that do not
  carry code (safetensors, GGUF, JSON and text); in 0.3.0 to 0.5.0 it put back any format, including formats that can
  carry code. A model left incomplete reads as such and can be downloaded again.
- **What erasing did in 0.5.0** (#2358): erasing a library that was not encrypted overwrote only the first page of
  its main database on every system, while the result said the store was crypto-erased; the rest was deleted but not
  overwritten and may remain recoverable from the drive. Copies of an encrypted library's key salt could remain in
  its write-ahead log, readable only by someone who also knows the passphrase. 0.6 overwrites an unencrypted main
  file in full on Linux and macOS, says on Windows that only the first page is overwritten (#2546), and overwrites the
  whole write-ahead log and rollback journal. On an SSD or flash drive only the drive's own secure erase, or
  full-disk encryption whose key you destroy, makes sure old blocks are gone.
- **Libraries with published advisories updated**: Pillow 13.0.0 (#2332); pypdf, soupsieve, anyio, urllib3 and
  certifi (#2336); lxml-html-clean 0.4.7 (#2582); the optional vLLM install requires Jinja2 3.1.6 or later (#2563).
- **The fetch guard** refuses the shared address range 100.64.0.0/10, checks single-packet sends and works on
  IPv6-only networks through NAT64 (#2463, #2472, #2465); airplane mode also blocks plain-http requests to a local
  proxy, name lookups and datagrams, including from the app's own event loop on Windows (#1855, #1883, #1886); the
  local AI is always reached directly, never through a system proxy, and an Ollama the app starts listens only on
  this computer (#2209).
- **Less to leak**: the interactive API pages are off by default (#1709); the evidence signing key is encrypted at
  rest (#1749, #1786); another website can no longer start the app's benchmarks and self-tests (#2000), and every
  button runs only when you press it (#1746);
  addresses in reports, field data and logs hide query values and path tokens (#2067, #2082); passphrases stay out
  of every log line, the libraries' included (#2079); an imported backup can no longer run SQL of its own (#2396).
- **Evidence bundles from a list of articles or a dossier** (rows 1178, 1188): in 0.3.0 to 0.5.0, a signed evidence
  bundle or a methods appendix made from a list of article ids could include articles that were set aside
  (quarantined), and in 0.5.0 so could the review shown before saving. Builds after 0.5.0, never a tagged release,
  could also include articles from a source being deleted, and a dossier's evidence bundle could sign such articles,
  titles included. They are now left out, as search leaves them out: the review shows how many were left out, the
  signed bundle records the count, and a list whose articles are all left out is refused before anything is signed.
  A dossier's page still lists them, and its file says how many were left out; a save whose counts no longer match
  the review is refused, and the review is read again.
  A signed evidence bundle or methods appendix made from a search no longer signs an article that was set aside, or
  whose source's delete opened, while it was being made: it is left out and counted, or the save is refused (row
  1197; for a source being deleted, builds after 0.5.0 only).
- **Your data stays when a Full uninstall removes the app folder** (row 524): in 0.2.0 to 0.5.0, the Full uninstall,
  and "Also delete the app folder" under Customize, deleted the app folder with your data inside it, library and
  signing keys included, although the app said your data was kept. Now a data folder or columnar store inside the app
  folder is kept whole, and the preview names what is kept. If you still run 0.2.0 to 0.5.0 and your data is anywhere
  inside the app folder (by default its `data` folder), choose Minimal, or first close the app, copy the whole data
  folder elsewhere, and start the app again to uninstall.
- **Uninstall on a pip install** (row 1288): in 0.2.0 to 0.5.0, if you installed the app with pip from a wheel or
  source archive on the Releases page, rather than with git and install.sh, the Full and Secure uninstall modes
  deleted the whole Python packages folder the app was installed into, with every other package in it. Now the app
  folder is deleted only when it holds the app's own install files and is not, nor holds, a Python packages folder or
  the Python environment the app is running from, nor sits inside that Python's installation folder, nor is or holds
  your home folder or a drive's root; otherwise it is kept, and the preview, the confirmation and the result say so
  and why. On a pip install they show the command that removes the app: `pip uninstall open-omniscience`. Installs
  made with git and install.sh, or with the offline installer, were not affected. With 0.2.0 to 0.5.0, remove a pip
  install with `pip uninstall open-omniscience` only, never with the app's Full or Secure mode.
- **Uninstall and other disks** (row 1289): in 0.2.0 to 0.5.0: Uninstalling can delete files on another disk. On Linux
  and macOS, if a folder or a disk is mounted inside the app folder, the app's virtualenv or (Secure mode) the data
  folder, the uninstall goes into it and deletes what is there; Secure mode also overwrites it. On Windows, Secure
  mode does the same with a junction or a mounted drive folder inside the data folder. Before uninstalling, unmount or
  remove anything mounted or linked inside those folders. Fixed in 0.6.0 for the in-app uninstall (Settings, or
  declining the legal terms): anything inside those folders that is on another disk or file system, a mount point, or
  on Windows a junction or volume mount point, is kept untouched (on Windows, from reading the code and the
  Windows-only tests, which do not run on every change), and the preview and the uninstall log name it (in Secure mode
  your data folder and columnar store themselves are still wiped wherever they are, as you chose them).
- **Key files read with a bound** (row 1293): in 0.2.0 to 0.5.0, a key file placed in the app's data folder could make
  an evidence export, a methods appendix with its bundle, or a custody signature take minutes before the app refused
  it (a large RSA key costs minutes of prime checks, and a password-protected key can name billions of derivation
  rounds); builds after 0.5.0, never a tagged release, could do the same while importing a backup that carried such a
  key file. A key file is now refused before it is parsed when it is over 2,048 bytes, is not in a form this app
  writes, or names more than 100,000 derivation rounds, and a backup's carried key is checked once per backup and left
  out with the reason.
- **Turning on encryption while the app was saving** (#2682): in 0.2.0 to 0.5.0 on Linux and macOS, turning on
  encryption while the app had a store open could lose what the app saved to that store in the moments right after,
  and could stop the app at that moment. If you turned encryption on while the app was idle, there is nothing to do.
  If it was collecting, importing or otherwise saving then, look at what it saved around that time: anything missing
  can be collected or imported again. Windows was not affected. Encryption now reads a private copy of the store,
  made by the app's own database engine, and never opens the store itself; the copy is overwritten and removed when
  the step ends, and one left by a crash is removed later (within limits stated in the per-item lines). A store that cannot be copied stays
  unencrypted, with a plain message. **This needs more free space:** turning on encryption now needs about three
  times the store's size free (the file and its write-ahead file), up from two, so a 130 GB library needs about
  390 GB free; the message says how much is needed and how much is free. It also takes longer on a large store.
  The overwrite is a precaution only: SSDs and copy-on-write file systems can keep old blocks.
- **Finishing encryption at unlock on Windows** (#2681): at unlock, the app finishes encrypting any store an earlier
  encryption left unencrypted. If another connection is still holding the custody log's write-ahead file at that
  moment, the app tries again for about three seconds; if it is still held, the log stays unencrypted with every
  entry kept, its status says "Not finished", and the next unlock tries again. A source store that is saving at that
  moment likewise waits for the next unlock, and its save is kept. On every system, a store other than the library
  that another program writes to while it is being encrypted is left unencrypted for the next unlock, never swapped.
  Stated limits: such a write is seen by the store's size, modification time and write-ahead file, so on a disk with
  coarse times (FAT, exFAT, HFS+) one that changes none of them can go unseen, and on Linux and macOS a write in the
  instant before the swap is not seen.

### Elections and climate (row A)

- **A Climate tab** (#1935): six published records (GISTEMP, NSIDC sea ice, the Oceanic Niño Index, USGS monthly
  earthquake counts, Our World in Data CO2 and energy, one GHCN-Daily station at a time), each fetched by one button
  behind the network consent; each names its source, licence and last fetch, a re-fetch stores only new or revised
  values, and a failed fetch is shown with its date and reason. A Your place subtab gives weather anomalies against
  the 1991–2020 baseline (#1947, #1760). Fire detections and air quality are not included, and the tab says so
  (#2173).
- **IPCC AR6**: the four Summaries for Policymakers can be fetched into the corpus on a click, after the site's
  robots.txt (#1759, #1804).
- **Elections**: the calendar states, for each country at the coverage floor, where its next national election
  stands; the Agenda has an Elections coverage view, projected dates from a sourced recurrence rule, and the
  snapshot's date (#1773, #1828, #1829, #1848, #2177, #2221).
- **Statistics**: the directory says how many agencies have a hand-verified news page, and a script proposes each
  agency's page for a person to confirm (#1969, #2084).

### OpenStreetMap change tracking (row B)

- **Daily change files**: the Places page brings a cut country up to date from the mirror's daily files, behind
  the network consent, with the run in the task manager (#1712, #1720); each applied file records which tag changed on
  which day (#1728). When the mirror no longer reaches back, the next update cuts the country again from the extract
  you downloaded and says so (#2668).
- **The World map's OpenStreetMap panels**: how the map is changing per country; brands, contact channels and data
  freshness; places by country and by region; the full ranked table beside every map, areas not downloaded hatched as
  no data, OpenStreetMap credited (#1730, #1735, #1736, #1946). Stored summaries make them fast (#1738, #1741,
  #1743). Close in, the app draws streets itself from the roads already on this computer (#2134).
- **Dates stated**: Living sources shows the daily files and each re-baseline as a dated event, and every map states
  the date of the OpenStreetMap data it draws (#1725, #2222, #2272).

### Laws (row C)

- **Coverage per country**: every country of the world in one of four states (tracked, verified but not yet tracked,
  unverified, no eligible source), never blank and never scored (#1710, #2153), ordered by population reached once
  a population table is placed (#1945).
- **One treaty, one law**: the language versions of a treaty become one law when its catalogue row declares an
  identity; shown on a synthetic treaty only (#1717).
- **Topics**: thesauri such as EuroVoc are built on your computer from a file you downloaded (#1809, #2083), and
  topic tagging reaches Chinese, Japanese, Khmer, Lao and Burmese (#1945, #1976). German federal law is read from the
  portal's XML (#2156), and a law's reader page shows which provisions changed in each stored version (#1959).

### Wikipedia (row D)

- **Coverage per edition** in Living sources and in Field data: pages seen over the edition's total, the full-text
  share, the last event and the gaps, with the reason a total is missing (#1706, #1727, #2218, #2223).
- **Located data on the map**: addresses from infoboxes of organisations and public places (#1948), and the
  coordinates of followed pages on the Living sources map layer (#1980).

### Help, the interface and new tools

- **Help in 12 languages** (row E): the manual, the quick start, ETHICS, ARCHITECTURE, DESIGN, GOVERNANCE and
  CONTRIBUTING, each with a visible note that the text was written by AI (#1944, #2157, #2164, #2018, `R721`).
- **A Simple view**: a top-bar switch to task views (Today, Read, Search, World, Numbers, More tools), details one
  click away; the full interface is unchanged when it is off (#1953, #1998).
- **Medical papers** (Advanced): PubMed update files fetched behind the consent, a Medical papers tab in Explore,
  and backups that carry them (#2148, #2169).
- **Dossiers** show their rails as tabs and can be exported as a signed file anyone can check offline (#2161,
  #2139).
- **The app can run with the browser closed**, with a terminal panel and an activity log (#1817, #1852, #1928), and
  Settings → Advanced → Updates offers only published releases (#1810, #2200).

### Imports, speed and storage

- **Imports**: many backups with different passphrases in one run (#2022); the queue prepares the next backup while
  the current one merges (#2405); the run at a glance, and safety copies listed one by one (#2408, #2410); the last
  step waits for a job that is writing instead of discarding the merged work (#2621, #2642); a backup that can never
  be imported is caught before the import starts (#2061).
- **Faster**: the re-index after an import, the junk-page check, keyword import on small machines, text search on
  large corpora and Explore's keyword views (#2023, #2024, #2034, #2384, #2481, #2497); each figure is stated with
  its store in the per-item lines.
- **Storage**: backups carry Living sources, laws, maps and medical papers (#2036, #2169); each separate store can
  be rebuilt from Settings → Maintenance (#2220); an older library can be rebuilt at the current storage settings
  (#2044). On an install that keeps its data unencrypted, that rebuild reads a private copy of the store, as
  encryption does, so on Linux and macOS it can no longer stop the app or lose what the app saves to that store
  meanwhile (#2682); it needs free room for one more copy of the store.
- **Memory on a large library** (#2712): Home's rising keywords are read from the per-day keyword counts day by
  day, merged as they stream, keeping only the keywords that pass its floor, with the same numbers shown. An earlier build of
  this cycle loaded the totals for every keyword of the whole window at once, twice over, and on a large library the app could be stopped
  for running out of memory a few seconds after Home loaded. On a synthetic, unencrypted library of 8 million keywords,
  that read now needs about 0.4 GB more memory instead of about 2.4 GB; 0.5.0 did not have it.

### Restore, erase and uninstall

- **Restore**: only one restore into a data folder runs at a time (#2562); each file is checked against the
  backup's checksum, never overwrites what it finds and is called verified only after it is read back (#2568);
  links, pipes and devices in a backup are refused (#2274, #2277); only the app's own signing keys are put back
  (#2340).
- **Windows**: a file whose name Windows cannot hold is left out and counted instead of stopping the restore (#2544,
  #2671); an erase removes the database names the app had open (#2590); the uninstall helper starts on its own and
  receives its plan privately (#2592, #2529); repairs, volume backups and the safety-copy list work as on other
  systems.

### Open at this release

The named `0.6.1` items are in `docs/product/RELEASE_0.6_GATE.md` §1c and §1d; none blocks the tag (`R952`).
Changes that force a full re-analysis (the first-bump list) are held for one update after `0.6.0` (`R953`).

## 0.5.0 — the investigator's desk (the `0.5` cycle, version set 2026-10-26)

The `0.5` cycle is about **working a story**: asking one question across every search need, following
a claim from a headline to its sources, a place from a news article to its map, and a law or a
Wikipedia page through its revisions. It also carried a long second half that began, again, as field
reports from instances past a million articles: the keyword rollup that crashed them, the write gate,
the connection pool and the evidence the app keeps when it ends badly.

**What this release does not claim.** Every row of the gate,
[`docs/product/RELEASE_0.5_GATE.md`](product/RELEASE_0.5_GATE.md), is built and verified as far as a sandbox can verify it
(fixtures, generated stores, and Chromium walks on seeded plaintext stores, plus the per-release encrypted click-through, run on
`21a888c42`: both seeded states walked in through the real unlock screen and measured encrypted at rest, and nothing found was caused
by encryption; the walk's two product findings are item 22, open, and item 23, closed as by design), except two artifacts that are not built at all: row C's gazetteer (S4) and
row E's admin-boundary files, both of which wait on an operator build. What only a real install can supply is
listed as named open items for `0.5.1`: the real pre-migration restore (row B, J), the reference-VM OSM
ingest and the gazetteer and admin-boundary artifact builds (rows C, D, E, L), the Wikipedia walk run for a
stated period on both transports (row F), a law's 2019 text on one real source (row G), the weights digest
values, and a person's own click-through of each surface. Figures quoted below are labelled **generated**,
**measured** or **estimated** where the gate text labels them, and the release notes generated from
`docs/ledger/shipped.csv` carry the per-item PR numbers.

### The investigator's desk

- **The advanced search**: one builder for every search need, with `NEAR`, prefix and column filters,
  saved searches as watches, permalinks, and the same parameter set on export (#1198).
- **The Claim Workspace and the Conjunction Lens**: a claim walked from its first sighting through
  corroboration, reachable from every vertical (#1205, #1210, #1220); a dossier seed joining one
  Wikidata item's news, web and Wikipedia coverage (#1226); the onboarding tour and the signed-evidence
  review (#1240); a bulletin carrier for the OpenStreetMap completeness card (#1245).
- **The entity spine**: Wikidata items keyed by QID, the Place entity and its card, places and Wikidata
  items carried in backups (#1206, #1257).
- **Explore**: Search and the analysis as one sidebar page, and a three-step interface-depth dial
  (Essentials, Standard, Full) instead of gates (#1208, #1229).

### OpenStreetMap and maps

- **The OSM lane**: extract readers and an encrypted `osm.db`, the change model, a country picker that
  stays off until chosen with its costs shown, the full-history planet download (sized and consented), the
  places search and the local geocoder, tag completeness per region, and a canvas map under published
  caps (#1212, #1214, #1217, #1223). A reference run is one command, `scripts/osm_reference_run.py`
  (#1317); the lane stops by name before the kernel would kill it (#1424).
- **Maps**: OSM admin boundaries keyed ISO 3166-2, the ranked table in full beside every choropleth, maps
  that open on OSM's border convention with its date, and a border file split into a small world file plus
  per-country detail (#1213, #1215, #1218, #1230, #1266).

### Wikipedia and laws

- **Wikipedia**: the allpages walk for the never-edited tail (off by default), the WARM tier, the lane's
  own search index, «Add to corpus» for any version, one item across editions and pageviews beside press
  coverage (#1197, #1200, #1202, #1207, #1256).
- **Laws**: one version reader, point-in-time search and analytics 3 to 5 (#1203).

### Countries, sources and the keyword rollup

- **ISO 3166-1 alpha-3 in the store** (row B): the country form is a fact about the store, and
  `open-omniscience migrate-countries` moves it with a verified safety copy and a journal; every JSON
  payload speaks alpha-3 through one boundary; the shipped catalogues were rewritten and the
  Hindi and Bengali tokenizer fixed (#1402, #1410, #1417, #1419). Generated evidence only: 4.7 M rows in
  16.4 s; the operator's real run is a `0.5.1` item.
- **A source is keyed on its feed** (row J): one outlet can hold several feeds, every gate that states
  independence counts outlets, a restore hands a verdict to a new sibling feed in the disqualified
  direction only, and the outlet is kept as an integer by three triggers (#1425, #1430, #1433, #1461).
- **The in-memory keyword rollup no longer holds the corpus in memory** (the crash this cycle chased):
  staged in shards sized from the engine's own limit, declined as the limit rather than retried, and
  checkpointed before the aggregate (#1310, #1422, #1427).
- **Stoplists are ours to grow**: nine curated batches reach the stored keywords and the Home cards, and a
  user is never asked (#1331 and the batches after it, R111).

### Data safety and storage

- **Backups and restores**: differences from a restore are listed and reversible (#1237, #1242, #1252, #1265);
  a restore holds settings writes from the carry to the replace (#1375) and a shared file is written
  under a cross-process lock and a unique temp where several servers share a folder (#1454);
  the export pauses collection while it copies (#1216); the custody import streams in slices (#1193); the
  data drive may be an external disk with a marker that is never recreated (#1219).
- **Write gate, pool and disk**: the collector may not take the last pooled connections (#1243); a
  storage guard pauses collection when the log is pinned or the drive is nearly full (#1279, #1283); a damaged
  file is noticed, named and contained per file, with a repair at start-up (#1325, #1346); a boot page check
  and a durable storage-events journal (#1389, #1384).
- **Interrupt safety**: wait loops and shared-state context managers were audited against the rulings that
  came out of the crash reports (R144, R161 to R165, R171).

### Diagnostics and what the app keeps when it ends badly

- **One Diagnostics button** builds a Quick or a Thorough archive in numbered parts, with the vitals history,
  a session record per boot and the launcher's exit, stop and stderr evidence for bash, PowerShell and macOS
  (#1354, #1286, #1323, #1444; built and fixture-tested, the macOS and Windows runs are 0.5.1 open item 12 in the gate's §1d). A crash report carries the thread kind, the C library's abort message and the
  kernel's kill counters.

### Privacy and safety

- **The passphrase may not reach a file, a log, a report or a screen**: a sweep of every sink, a guard test
  per package, and a scrub at entry that fails closed (the sink sweeps, #1348 to #1420).
- **Redirects leave only to a host on the lane's list, on every hop** (#1393, #1394, #1409); the urllib3 log
  filter fails closed (#1423).

### Open at this release

The named `0.5.1` items are in `docs/product/RELEASE_0.5_GATE.md` §1c and §1d; none blocks the tag
(`Q62` = a, `R187`).

## 0.4.0 — living sources (the `0.4` cycle, version set 2026-09-28)

The `0.4` cycle is about **sources that change over time**. A news article is fetched once; a
Wikipedia page, a law or a map is revised, and what matters is the revision. `0.4` gave those
sources one substrate and the first lanes that collect them, and rebuilt what a large,
multilingual corpus had outgrown: the import, the export, and keyword search across languages.
Much of the rest began, again, as field reports from instances past a million articles.

**Tagged `v0.4.0`** (a GitHub pre-release of 2026-09-28) by the maintainer. The first cut sat on a
commit whose `pyproject.toml` still read `0.3.0`, and the release workflow refuses a tag that
disagrees with the package version, so the version was set to `0.4.0` afterwards, for the tag to
move onto. The gate is [`docs/product/RELEASE_0.4_GATE.md`](product/RELEASE_0.4_GATE.md): at the
tag, row F was closed and row G closes with the version; the click-through clauses of rows H to U
had passed a delegated walk on an encrypted install; and the operator runs listed at the end of
this section were still open.

### Living sources

- **One substrate for versioned sources**, with one encrypted database file per collection lane
  beside the corpus (#1154).
- **Lanes replace the scheduler mode.** Press collection and every other kind run side by side
  as lanes (#1178); each lane names the route it leaves by in the consent popup (#1183), and
  Settings → Storage shows each lane's size, its published budget and its measured growth
  (#1182).
- **The Wikipedia lane**: metadata for every edit in twelve editions from Wikimedia's
  EventStreams, full text for the pages the corpus mentions or tracks, a top-bar toggle, a setup
  wizard, the diff and a map layer (#1155, #1156), on a version anchor with one consented size
  read (#1038).
- **The law vertical**: the three L0 defects fixed, a metadata model, an adapter framework, the
  first analytics, gazettes as streams with real coverage denominators, and a 44-row vetting
  board for the maintainer (#1023, #1157).
- **A Living sources tab**: one view of what changed in Wikipedia, law and maps (#1185).

### Keywords and search across languages

- **Keywords in the reader's language**: a label grammar, a three-tier translation ladder,
  lemmatisation at extraction, the language of each mention, and a consented Wikidata load of
  concept rings (#1148); older keyword forms fold to their base form (#1186).
- **One cross-language concept behind every search path**, with a cap switch, per-form counts,
  watches that follow the ring, a bulletin that uses rings, and stacked charts (#1149 to #1153).
- **Chinese and Japanese split into words, Arabic spellings folded** (#1187); Chinese is now a
  managed keyword language on default installs.

### Import, export and backup

- **The import lifecycle**: a fresh page, four visible stages, one poll chain (#1144); imports
  adding more than 20,000 articles no longer fail at the search index (#1192); and the custody
  import reads the imported chains in slices instead of whole, after two ~1M-article imports ran
  out of memory there on a 7 GB machine (#1193).
- **The export**: a dated `OpenOmniscience_Backup` folder, verified after it is written, with a
  completion panel and a `BACKUP_SUMMARY.md` (#1145).
- **One backup-format bump** carrying five new payloads, with every older format still readable
  (#1146); same-engine backups carry their derived rows (#1171).

### Maps and places

- **Equal Earth** on every map through one projection seam, Natural Earth 50m, and contested
  borders drawn for both claims with a worldview toggle (#1143).
- **ISO 3166-1 alpha-3, step 1**: display and boundary, a normalising loader and the filename
  rule (#1147).

### Sources and collection

- **Qualification is the admission gate**, with an editor for shipped verdicts and a splice
  report (#1158, #1159); 80,000 candidates were measured and triaged into 2,151 new sources,
  taking the catalogue from 3,429 to 5,580 (#1108).
- **The collector was CPU-bound, not download-bound**: its per-article CPU cost fell about 2.2×,
  from ~160 ms to ~73 ms (#1110).
- **Network budgets**: a per-process bandwidth budget, Crawl-delay deferral and a loopback rate
  limit (#1142); statistics refresh is on by default (#1179).

### Consent and safety

- `docs/SECURITY.md` enumerates every host the tree can reach, by lane, and the consent popup
  lists them per lane (#1135, #1136).
- The SSRF guard checks at connect time (#1031); OpenTimestamps anchoring asks for consent on
  every path (#1047); protected mode carries the operator's proxy on every request or refuses
  by name (#1180); a stored XSS, a zip-slip check and a mass-assignment hole were closed (#1045,
  #1087, #1061).

### Field reliability past a million articles

- The stall cascade's root cause, a write gate that spanned a whole-corpus scan, is gone
  (#1126), with the rest of the 2026-09-11 field-diagnostics batch (#1115 to #1130).
- Slowness at 1.3M articles: the drain runs like the import, the collector can no longer hold
  every connection, and Insights stops reading 1.1M rows (#1164 to #1170).
- Out-of-memory crashes: the next crash records how it ended, heavy reads stop at the memory
  guard's floor, and the keyword clean-up and Home card reads are bounded (#1190); a crash report
  keeps the last C-heap reading taken before the final peak (#1194); collection workers read
  their source through their own session (#1184).
- The launcher caps glibc's malloc arenas at two (`MALLOC_ARENA_MAX=2`, R114, #1304): the app's many threads
  leave memory they free held by glibc's heap, and the first reading taken inside a crash found
  28.8% of its anonymous memory (988.7 of 3,437.3 MB) in that state. An instance has it from its
  first launch through the launcher after an update, an operator's own value is kept, and the
  diagnostics say which instances run with it, reading the setting the way glibc does (the first of
  two entries, a plain number, not under a malloc replacement the process actually loaded, and not
  under a `GLIBC_TUNABLES` arena limit, whichever copy of that variable glibc reads). The
  cap is the server's alone: the launcher gives it to that one command, so the browser it opens does
  not inherit it, and the Ollama and vLLM processes the server starts leave the launcher's default
  out (a value the operator chose still reaches them).
- The 0.4 release run (Settings → Advanced → Diagnostics) no longer records a restore that failed as
  measured (#1312): a restore its engine refused, or that died, now reads `error` with its own words,
  a resumed run retakes it and asks for the passphrase again, and the passphrase is kept out of what a
  kept fresh install leaves on the drive (and out of every form a half-written file holds it in), out of
  the exception texts the P0 check writes into its report, which the debug bundle carries, and out of
  the engine's failure lines (a failed decrypt's own words are scrubbed where the verify makes the line,
  so the volume verify's status, which an endpoint serves, never carries them either; #1318). Every
  restore attempt has a directory of its own, so a second run in the same server never restores into
  an earlier kept install, and the restore's output is read while it runs, so a child that says more
  than a pipe holds is no longer left blocked until the run is cancelled.
- The search-timing logs (`search_timing.jsonl`, `search_timing_browse.jsonl` in the data folder) no longer repeat
  their explanatory text on every line (#1312): a line is the measurement only, a fifth to a tenth of what it was (a
  browse line about 195 bytes, not about 1,940), and the report carries the words each measurement was made under (what each
  phase covers, where the clock starts and stops) once per kind, as `record_method` and `record_caveat`.
- Every session's record now says which memory tier it was resolved to, and when (#1318). The tier
  decides the connection pool, the page caches, DuckDB's memory limit and whether the in-memory keyword
  rollup runs; it is decided once per process from the RAM total read at that instant, and a machine
  whose memory moves afterwards (a virtual machine with ballooned memory) keeps the tier of its start.
  The boot record, the previous session's crash report and the chronology carry the reading it was
  decided from; the soak window carries it too, with the tier the machine would resolve to now beside
  it as a fact, for the process that was running at the export. The boot record also names the
  allocator and whether an operator forced the rollup either way.
- The volume backup, restore and verify jobs, the single-file restore's log line and the import queue keep the passphrase
  out of what a failure writes down (#1336): the job's status (which `GET /api/backup/v2/volumes/status` serves and the task
  manager reads), its log, its run journal and an import item's `error` carry the exception's words with the passphrase,
  and a restore's corpus passphrase, taken out. No message on those paths named one when this was written; the rule is that
  no path that could is left unscrubbed, and a test now holds the next handler in those files, and the next module that
  holds the passphrase and writes what it catches, to it. The one handler of the lock screen that wrote a traceback in a
  function holding the passphrase (the failed drop of the pool's connections after a failed unlock) writes through the
  same helper, and its module is held to the rule too.
- The places where any module's exception becomes a record take every passphrase the process holds (the unlocked session's,
  `OO_DB_PASSPHRASE` and the signing keys' `OO_KEY_PASSPHRASE`) out of the exception's words, in the forms the code writes one in (as typed, as an SQL statement
  quotes it, as `repr` and as JSON write it, and each written again by the others, up to three deep) and with a passphrase
  that contains another leaving no tail of the longer one: the 500 response and the log record of the global error handler,
  the error journal the debug bundle carries (before its 500-character and 1,500-character cuts, the frames of a traceback
  kept; the browser's own error reports are sent whole and cut only by the server, after the scrub) and a failed
  background job's error line (`/api/jobs`, the task manager), which also takes out the passphrase or password the job was
  started with. When the scrub itself cannot run, or cannot read what the process holds, the exception's class (or, where
  the writer has none to name, fixed words) is written and none of the exception's words. A passphrase of fewer than four
  characters, spaces not counted, cannot be taken out of free text (it would be a piece of nearly every message), so a text
  that holds one is withheld whole in the same way and a text that holds none of its shapes is kept: the app does not accept
  such a passphrase for a new store, but an older store opens with its own and the unlock holds it.
  A kept fresh install of the release run that holds such a passphrase loses the journals and reports that hold it (the run's
  report names them) instead of keeping them with it in. A password a library keeps as bytes (a mailbox's) is taken out of the
  `repr` of its bytes too, and a lock screen answer for a short wrong key says the message's own fixed words.
- The release run, the P0 check and the restore child write every caught exception through one helper, so that a handler
  that held no passphrase of its own (the pause and resume of collection, the live probes, the bundle read, the report
  readers) takes out the passphrases the process holds too, and the cut to a few hundred characters is made after the scrub.
- A key typed into a request, which the process does not hold until it is accepted (the lock screen's unlock, create and
  encrypt, the encrypted backup, the single-file restore, the volume backup, restore and verify starts, the import
  queue's and the mailbox import's password), is taken out of what a failure under that request raises and logs: the error that leaves is a `RuntimeError`
  that names the class of the failure, with the key out of its words. The server's own log of the exception after the
  handler has answered, and the log files and the console beside the journal, stay outside and are recorded in the open
  queue with the change that closes them.
- The columnar cache's encryption key is stretched like the corpus's (#MMMM): PBKDF2-HMAC-SHA512 at 256,000 rounds (SQLCipher's
  own count, which a test reads back from a live connection) over the passphrase and a random per-store salt kept in
  `analytics.duckdb.kdf`, where it had been one SHA-256 of the passphrase (the CodeQL alert `py/weak-sensitive-data-hashing`). A
  store without a valid sidecar is removed and rebuilt, never opened. The key is bound to the `ATTACH` as a parameter instead of
  being written into the statement, whose text the engine quotes when it cannot parse it (measured: a path with an apostrophe
  made it quote the first 16 to 24 characters of the key), and the path's quotes are doubled. No shipped build opens the persisted
  store yet (its secure backend is not bundled), so nothing a user holds changes; the sidecar and the engine's log go with the cache on a crypto-erase and an uninstall, and a test now fails on any fast hash of a passphrase-like name under `src/` or `scripts/`.
- A crash of the app leaves no core dump where the platform allows it (#CCCC; Windows is held by two settings that were not measured on Windows, below). Once the store is unlocked its passphrase and key are in the memory of
  the process that opened it, and a native crash asks the kernel to write that memory out, to a file or to a program that
  keeps it for weeks. Every place a process can come to hold the passphrase now sets its core-size limit to exactly 1
  before the passphrase is read or given to the engine, in its own process and not through a launcher line (a shell cannot
  set 1; `ulimit -c 0` leaves a piped handler a full dump, which was measured): the server, whether `_serve` starts it or
  `uvicorn`'s own command line does (the encrypted click-through starts it that way), the restore child, the OSM scripts,
  the encrypt command, and the store's own functions that hold a passphrase or give a key to the engine, so that a key typed
  into a request is guarded before it reaches the engine and not after the process holds it; children inherit it. Where
  the limit cannot be set (a launcher that
  already set it to 0) the process asks the kernel not to dump it instead, which is weaker and which every session's boot
  record says (`core_guard`); the forkserver the keyword re-index workers are forked from and each worker engage it too. On Windows, which has no core limit, the process error mode gets `SEM_NOGPFAULTERRORBOX` and the C runtime stops reporting an `abort()`, so a crash is not handed to Windows Error Reporting (not measured against a real Windows crash). On macOS the limit applies and a dump would go to `/cores`; that was not measured here. What stays outside: a dump a debugger or a dump tool the user runs takes, and whatever a limit of 1 leaves on a platform that has none. There is no option to turn it off. `python -m src.monitoring.core_guard` lists the crash
  dumps and reports a machine already holds, by name, size and date, and opens none. The Ollama and vLLM servers, the
  weights download, the Ollama installer script and the uninstall watcher (which outlives the app) that the app starts
  inherit the limit and no longer inherit the passphrase (`OO_DB_PASSPHRASE`, and `OO_KEY_PASSPHRASE`, which wraps the signing keys, are dropped from the environment they are
  given): they have no use for it, and a copy in their environment is in their memory, in `/proc/<pid>/environ` and in
  anything a crash of theirs writes. The passphrases the process was started with also leave its own environment as soon as the store module has read them, so a child started by `exec` with the parent's environment (the standard library's resource tracker, the forkserver) begins without them; the app reads them from `secret_scrub`, and the data-drive restart, which is this program again, is handed them by name. A test walks `src/` and requires every call that starts a process to pass an
  environment or to be listed with the reason it may inherit the server's (the fixed local read-only tools such as
  `nvidia-smi` and `journalctl`, and the app's own code).
- A passphrase typed into the address bar no longer reaches a journal the bundle carries: the error journal's HTTP entries, the latency log, the pool's endpoint, the request metrics and the unhandled-error and rate-limit lines name the request by its route template (a fixed label where no route served it, as for the 503 a locked app answers before routing) and by a standard method only; a journal line written before has its path withheld when read. The library's own rate-limit warning, which names the path the client typed, is dropped at its logger (the app writes the same event itself, naming the route); a request a mounted app answers (`/static`, `/metrics`) is named by its mount; a browser report of a failed fetch drops the URL's query and fragment; and a journal line written before any of this that holds a path or a query (the unhandled-error line, the rate-limit line, the library's warning, a frontend report) has it withheld when read. The server's own access line is covered by `AccessLineFilter` (`src/utils/access_log.py`), which the app attaches to the `uvicorn.access` logger itself, so it holds however the server is started: a standard method, the route template (an included router's effective path too) or `(no route matched)`, no query, and the client only when it is an address (behind a trusted proxy `X-Forwarded-For` is free text; the rate-limit line follows the same rule). The server runs with WebSockets off, and a filter on `uvicorn.error` labels the three WebSocket lines the same way; a record the filter withholds loses its exception, stack and extra fields; the shipped nginx samples keep no access log. What stays outside: uvicorn's trace-level scope dump and a reverse proxy's own log.
- **A crash now leaves its own evidence in the session ledger, one record per session** (item B1). Only the seed wrote the marks into an end record, so a crash loop kept the evidence of its last crash and the earlier ones read as `clean: false` and nothing more. Every unclean end now carries its own session's peaks with their times (`previous_peaks`), what the memory was made of at the RSS peak (`previous_at_peak`) and the newest heavy snapshot's essentials (`previous_pressure`: why it was taken, the readings, CPython's block count, the guard's block with what the release ladder last gave back, and the three busiest threads by name and innermost frame, every path in a frame tokenised so nothing under the home directory is written whole). Each of the two records is cut to 2,048 bytes of JSON and the cut says how many threads and fields it left out. The sidecar carries the ledger's session id and a sidecar of another session, or of none, is no evidence: the end then says why (`previous_evidence_missing`: `absent`, `unreadable`, `another session` or `no identity`). The release ladder's last record is rebuilt from an allow-list (`release_view.allow_listed`: numbers, step names, a skipped reason, and an error as its class only; the ladder records the class alone) and is shown only for the engagement it belongs to. A heavy snapshot also carries a `holders` block read from plain counters only (the pool's, whether each columnar serve holds a connection, and the SQLite page caches' upper bound, labelled as one), which opens no connection and takes neither the write gate nor a serve's lock (the pool's own counters are read under the pool queue's lock for an instant). The boot record names the build (the checkout's commit where there is one, a hash of the source files' bytes and the schema head), so an update reads as an update, and a new bundle member, `boots.json` (`src/monitoring/boots.py`), lists the last ten boots joined with their ends, cut oldest-first to its budget with the count named. A measured recount of crash 091717's 186 samples: available memory was at 64 MB or less in 105, under 100 MB in 122 and inside 44 to 60 MB in 66, so the earlier "44 to 60 MB in 122" reads "under 100 MB in 122". Paths in a diagnostic text are replaced first as the process's own roots in every written form (either slash, doubled backslashes, Windows case, every home the process can name, a user name with spaces), then by the shapes any profile takes, UNC and `~name`; a boot record's build id is a whole 40- or 64-character id or nothing; `boots.json` says a damaged ledger by its class only.
- Importing the app no longer opens the store: two module-level wiki clients read the settings store at import, and closing that connection deleted a leftover `-wal` before the boot reading of it (so on every start since the settings moved into the store the `-wal` at the boot line said nothing about the previous end; the unclean-end verdict is the sentinel's and is unaffected). The clients now build their HTTP session on first use and follow a switch to protected mode without a restart (the Wikipedia event stream too: an open connection ends at its next event and the next one opens over the new transport), the default start (`open-omniscience`) takes the boot reading before `init_db()`, a settings read opens the store read-only (and, on a plain store, is retried read-write only where a read-only open cannot see a hot rollback journal; a locked, wrong-key or damaged store is never retried), a Windows network share opens read-only with the URI form SQLite accepts, and a settings update (safety, app, scheduler, custody) refuses to run when the stored settings cannot be read, instead of rewriting them from the defaults. **A locked, damaged or vanished settings store (or a corrupt legacy safety file) now makes every fetch refuse instead of going out direct:** the transport choice is unknown, not absent, so nothing leaves until it reads again (the consent popup says the settings could not be read, not that no proxy is configured); a damaged stored value is replaced by choosing the connection again in the safety settings (a full save), while a locked or unopenable store is never overwritten (the app, scheduler and custody preferences have the same way out for the user's own save from the settings page, and every such save reports in `reset` the fields it did not supply, which are back at their defaults; the panic wipe now also takes the app offline, first of its steps, because the settings read after it is a first run; a replacement reads once more first so a value repaired meanwhile is kept, and the scheduler's replacement writes off the network-starting fields the save did not supply), a client that already holds a session keeps its transport, and a first run with no store still starts with the defaults, offline. (A store that vanishes mid-run is noticed only for a setting that is not yet cached; a cached one keeps being served until the cache is cleared.) The same sweep drops the exception as the cause of the route layer's responses and puts the run journal and the newsletter import in the passphrase guard's table, and the session ledger (`session_hwm`) logs through the scrub, writing an exception's words only after it.
- A passphrase that cannot be taken out of the environment at start is recorded on the boot record by the class of the failure (`env_take`), a value set in the environment later no longer hides the one taken, the ephemeral relaunch is handed what was taken, an older unhandled-error or rate-limit journal line is kept only when its whole head is the new shape (a path with spaces keeps no word), the client is written only as the address it parses to (an IPv6 scope id is not one), the nginx samples write no access log and no error log (nginx adds the request line to any line raised while a request is served, at every level; run `nginx -t` before a reload, since a refused one is not logged), the production sample sets `pid` once, a diagnostic path rewrite replaces `/var/home/<name>` and UNC profile directories too, an apostrophe inside a profile name (`O'Brien`) is no longer left behind by the path rewrite, a long run of backslashes is read in linear time, a failed take reaches `boots.json` (the member is not in the debug bundle yet), the take runs before the boot record on every start, and the previous session's marks reach `session-forensics.json` only through the ledger's session id and the release allow-list.
- The passphrase is kept out of every log handler the app builds, the server's own included (a last check on each,
  `SecretFilter`, which hands the handler a scrubbed copy of the record and leaves the record itself as it was, so the
  error journal, which scrubs its own records and counts what it reads off the words as logged, is not behind it; every
  handler that exists when a process first holds a passphrase or gives one to the engine carries it from then (the
  last-resort one, which writes to `stderr` before the journal is installed, among them), and every handler built after,
  whoever builds it: `dictConfig`, `fileConfig`, `basicConfig` and a library's own `addHandler`), out of
  the run journal's error line (`runlog.run(secrets=...)`, the single-file restore hands it the passphrase it was typed),
  out of the server's fatal-exception record in the crash trace and out of the newsletter import's journal line and
  status; the error journal's records written before any of this existed are scrubbed when the debug bundle reads them
  (the file is not rewritten); and a passphrase that holds a character that cannot be written as UTF-8 (a lone
  surrogate, which a JSON body can carry) is refused with fixed words, at the key derivations, the store's key, the encrypt
  tool and the release run's start, resume and hand-over of its passphrase to the child it restores in, because the error
  Python raises for it names the character and holds the whole text. The server's access line is written by a formatter of
  ours (`src/utils/access_log.py`): the server's own raised for the record the filter hands it when it withholds a line,
  which printed `--- Logging error ---` for each such request and wrote no line. `tests/test_secret_filter.py` pins that
  no module builds a log handler without the
  filter, writes an exception that carries the key through every handler the app configures at boot, in the order the app
  starts them (the server's logging configuration, then the journal, then a handler a library adds afterwards), and pins
  that every interpreter the project names is Python 3.12 or later, the version from which a filter may hand a handler a
  copy of the record. A failed unlock, a failed create and the crypto-erase also close the columnar cache's open connections,
  which keep their key inside the engine until they are closed.

### Interface and translations

- The remaining 470 interface strings keyed and translated into all twelve languages, with a
  third i18n gate (#1160, #1161); the Observatory tab ships (#1033).
- Two delegated click-through walks on an encrypted install found 234 defects; all were fixed,
  and a third walk that checked the fixes passed (#1191).

### Still on the board, not in this release

The gate's operator runs were open at the tag. Row **B** (the ≥ 72 h soak) has since closed: on
2026-10-01 the maintainer accepted instance 090243's 72-hour run of 19 to 22 September, with its
hourly memory readings as the evidence (the gate records what that close does not claim). Row **D**
(the soak-window report, readable from one artifact) closes on the same run's own report: its
six blocks over the 80-hour window, beside the collector check re-taken in the same phase. Row **A**
(the committed full import that re-checks every source) was attempted in the same round of release
runs, all started on 19 September, and stays open; the gate records the field evidence the
2026-09-30 diagnostics add. Row **C** (diagnostics on the ~1M-article instance), row
**W** (the Tier-A quarantine run) and the operator halves of rows **H** to **V** (the maintainer's
own click-through, the real restores, the removable-drive export, the keyword and search reports,
the encrypted-install upgrade, the law vetting board, the source shortlist run and the session
allowlist) are listed in the gate with what each must show.

## 0.3.0 — measured & verified (the `0.3` cycle, version set 2026-07-18)

The `0.3` cycle is about **turning instruments on real data and believing the answer**.
Where `0.2` made a large corpus survivable, `0.3` ran the app against one — ~1M articles,
21 GB, encrypted — and spent most of its effort on what that surfaced: an import that took
nineteen hours, a merge that silently dropped columns, an AI backend that could not start,
analytics calibrated at 2k articles and inverted at 500k. Almost every entry below began as
a field report rather than a plan.

**Tagged `v0.3.0`** (a GitHub pre-release of 2026-08-23, a lightweight tag at `917e8095`), taken as
the `0.3` close by the maintainer on 2026-09-27 (`RC01` = a). The gate is
[`docs/product/RELEASE_0.3_GATE.md`](product/RELEASE_0.3_GATE.md): six rows closed against named
artifacts and three moved to `0.4` (rows 4 and 7b, and row 5, the article clean-up, as
`RELEASE_0.4_GATE.md` row W). A row closes on evidence a later reader can re-open, never on
"it was built".

### The AI stack

- **Two backends, one model, one question at a time.** Local inference used to mean Ollama
  or nothing. It now runs on **vLLM** where a dedicated GPU is present and **Ollama**
  everywhere else, behind one `LlmBackend` seam — so a feature is written once and the
  machine decides. Three separate questions that had been answered by one function are now
  answered separately, because they have different right answers: *routing* (who can serve
  this request now), *provisioning* (what will this machine serve with once set up) and
  *activation* (which backend do I start). Conflating them is what put an Ollama tag in
  front of a GPU machine and burned a sweep's whole retry budget against a daemon that was
  never running. The default model is **Ministral 3 3B** app-wide — the same model on both
  backends, so a cross-backend comparison finally varies one thing — chosen on a 48-item field
  translation probe over the models that actually answered, where it answered in the language asked for 98% of the
  time and never once returned the source text unchanged. Your own model still works: the
  field is there, deliberately buried.
- **vLLM starts, or says why it did not.** Ten consecutive field starts died and reported
  progress. Each cause was real and separate: the server was spawned on the app's own port
  (derived from `OO_PORT` now, not hardcoded); FlashInfer JIT-compiles its sampler on first
  use, so a machine with the NVIDIA driver but no CUDA toolkit died at the *end* of engine
  init with the weights already loaded; Ollama was still holding the card; a half-downloaded
  checkpoint was reported as downloaded. A **start journal** now records every attempt with
  its reason, because `server.log` is truncated by the next start — the instrument was being
  destroyed by the failure it existed to explain. The KV budget is derived from *this*
  checkpoint's published config rather than a 7B-class constant (0.1016 MB/token against an
  assumed 0.5), the reserve is absolute rather than a fraction that gave the least to the
  smallest card, and the equation is composed where the numbers are so it reproduces its own
  result.
- **A coordinator, so the background sweeps stop fighting.** Keyword triage, source tagging,
  language detection and perception extraction share one lane, round-robin, on the one
  backend — and a user-initiated batch preempts them with a visible notice. Every sweep is
  an on/off toggle with a persisted cursor, so a run survives a restart, a backend outage
  pauses instead of ending, and a paused run is never reported as finished. Constrained
  output runs at **temperature 0**: the sampling options had been dropped on the floor, so
  twelve perception-eval passes over one model and one gold set disagreed about which
  languages cleared the bar.
- **Extraction is gated per field, and the gate can say "unmeasured".** LLM who/where/when
  extraction ships as *candidates* in the AI layer — never the trusted keyword index — and a
  language is only enabled where the eval harness measured it. Each floor is applied against
  its own denominator, so an extractor that returns nothing cannot clear a hallucination gate
  by having nothing to hallucinate, and a field that was never tested is refused as
  *unmeasured* rather than passed or failed.
- **Background sweeps read the whole article.** They used to cut at 6,000 characters and say
  so — an honest disclosure of a gap that should not have existed. Long articles are now
  chunked and merged round-robin, so a budget is filled from across the document instead of
  from its opening. The one deliberate exception is language detection, which needs a lead
  sample and nothing more.
- **One button for every AI check**, reporting what it could *not* run and why, with the
  per-step timings; the AI pill turns green on its own and distinguishes *ready* from
  *working*. Local inference is refused by default only below a real floor — fewer than 4
  cores or under 6 GB of RAM with no accelerator — and the refusal is always overridable.

### Import, backup and the merge

- **The import page-cache rule was the bug.** A large import on a small machine spent 15.9
  hours inside a single merge step without finishing, while the same code merged smaller
  backups in seconds. The cause was this project's own 2026-07-30 change, which scaled the
  merge page cache *up* with RAM on the stated belief that an open transaction pins its
  dirty pages until COMMIT. SQLite spills them as the cache fills — memory tracks
  `cache_size`, not transaction length — so the rule handed the most memory to the machines
  least able to pay. The budget now only ever scales *down* from a measured ceiling, and the
  refuted reasoning is kept in place as an explicitly-corrected premise so it cannot be
  quietly restored. Two defects surfaced alongside it: **Stop is now honoured inside a merge
  step** (it was read only between steps, so during the step that takes the time the button
  was inert), and a failing cleanup `ROLLBACK` no longer replaces the real error on an
  encrypted store (`sqlcipher3.Error` is not a `sqlite3.Error`).
- **The merge stopped dropping things.** Fourteen columns and fourteen tables were being
  reported and never copied. A dropped column with a `NOT NULL` default is the dangerous
  kind: the row arrives populated with a plausible, legal value, so nothing looks missing —
  which is how a **disqualified** source came back from a restore as `unqualified`,
  indistinguishable from never-judged, and was laundered into the trial queue with its
  backoff ladder reset. Every copied table is now checked column-by-column against the model
  by an AST guard, and a table must join the handled set or the deliberately-ignored set —
  the middle state that read as intentional in the restore report is gone. Five tables with
  no unique constraint waited on a maintainer ruling about what "the same row in another
  corpus" means, rather than having one invented for them.
- **Imports got faster where it was measured, and honest where it was not.** The four
  whole-corpus costs a restore paid *once per backup* are paid once per run; the
  corpus-proportional merge steps are windowed by measured bytes rather than a row count
  (the same 20,000 rows cost 178 MB at 2 KB an article and 947 MB at 32 KB); the search index
  is built once after the merge instead of once per inserted article, which was 98% of the
  merge time on a 1.4M-article corpus; and the re-index no longer blocks the import.
  Windowing a deduplicating `INSERT..SELECT` changes *what lands* when the incoming rows
  contain duplicates of each other, so each windowed step must present one of three
  justifications and the refusals are recorded too.
- **A crash-surviving run journal** ([`docs/maintenance/RUN_JOURNAL.md`](maintenance/RUN_JOURNAL.md)),
  on by default. The import path was already well instrumented; every number it produced was
  held in memory and written once, at the end, on the success path — so a run that never
  reached its end left nothing at all, and "is it stuck or is it slow?" needed `ps` by hand.
  Milestones and a heartbeat now land on disk as the run goes, carrying the cumulative CPU
  of the parent **and its pool children** (the only pair that separates a healthy re-index
  from a deadlocked one), memory, swap, disk-free, WAL size and write-gate state. It refuses
  to guess: no `moving` verdict for a phase that publishes no counter, no zeroed field
  standing in for an unmeasurable one, no "crashed" where "killed, or its journal was muted"
  is all the file can support. It is also **bounded** — an early version put a breadcrumb on
  a per-statement path into the never-trimmed stream, which grew `run_logs` from 11 MB to
  1,615 MB in one merge and then made the app unbootable, because the boot-time reader
  loaded whole journals into memory before the unlock screen.
- **Exports are compartmented.** A backup no longer has to include the corpus: models, maps
  or Wikipedia dumps can go on their own, and the completion line names what is actually in
  the folder rather than saying "complete". The Hugging Face weights cache now rides the
  large-data backup — vLLM models were never being saved. The atomic swap at the end of a
  restore waits for in-flight corpus work instead of replacing the file under it, and honours
  a Stop while it waits.

- **A guard that could destroy the work it was guarding.** The first real diagnostics
  bundle from a field instance lost three of its members — the only three that drive the
  producer registry, and 400 s of a 713 s run — each finishing its work and then raising
  *"Cannot operate on a closed database"*, writing nothing. `statement_deadline` armed one
  raw connection when it opened and disarmed that same object in its `finally`, while the
  registry's WAL guard closes its cursor and commits mid-scan **by design** every 30 s; on
  a NullPool bind that closes the real handle. Fixing only the crash would have left the
  quieter half, because a progress handler is per-connection: after the first reconnect the
  deadline was **silently not enforced** — measured, a 1 s deadline let a runaway run 15.2 s.
  It now re-arms on reconnect and disarms defensively, and each half has a test that fails
  when the other is removed.

### Sources: qualification, discovery, and what is not an article

- **Qualification is the admission gate.** Every source — the curated catalog included, no
  grandfathering — passes a trial before joining regular collection, and carries a stamp
  saying what was checked (extraction validity, never editorial merit), when, and against
  which criteria version. A disqualified source is kept, not deleted, and gets a second
  chance on a capped backoff ladder rather than a permanent exclusion. Two defects in the
  first cut are worth recording: a source that produced *zero* evidence was silently promoted
  (missing from an aggregation reads identically to examined-and-clean), and fixing that
  turned an id-ordered queue into one that starved on its first permanently-unresolvable
  entry.
- **Verdicts accumulate across installs, and stop being permanent.** Two halves of one
  gap. Qualification work was already carried by a backup import — a source another
  instance judged arrives judged, and one this instance never judged adopts that verdict
  in both directions, with a local verdict always winning. What was missing is that a
  **qualified stamp never expired**: the only two selection queries picked unqualified and
  disqualified sources, so a verdict was reached once and re-examined by nothing. It is now
  re-checked on a flat ~6-month clock, and what that can honestly see is written down —
  the audit has no recency window, so a re-check catches a source that is broadly broken
  and not one that degraded last month against years of good history; its real value is
  measuring a source admitted on one or two articles against a baseline that did not exist
  yet at the time. **The re-qualification ladder shipped in `0.2` had never actually run.**
  Re-checks drew on the same per-pass budget as new candidates and were taken second, so
  with a backlog of tens of thousands of unexamined sources the budget was always spent
  before a single re-check was reached — correct code, unreachable. Re-checks now have
  their own budget, so starvation is impossible in both directions rather than tuned.
- **A fresh install starts from what earlier instances measured.** `configs/source_qualification.yml`
  ships verdicts earned by measurement on real corpora, adopted at boot onto sources the
  install has never judged — so the shipped catalog is effectively two lists, the sources
  already qualified by the app and the ones still to be, without splitting the curated file
  or restating a verdict in it. This is not the pre-qualified-by-curation stamp the ruling
  rejected: that refused an *opinion* standing in for evidence, and every row here is the
  same measurement the receiving install's own first pass would eventually have produced.
  Adoption obeys the merge's rule identically, disqualifications ship too (so a fresh
  install skips a known-broken source rather than rediscovering it over Tor), and an
  adopted stamp keeps its **original** date, so nothing reads as measured locally — while
  the receiving machine's own re-check clock starts at adoption, so a first download is
  quiet instead of re-qualifying the whole catalog it was just handed. The export reports
  how old the shipped verdicts are, since catalog freshness is now re-established by
  re-cutting the overlay rather than by every install redoing the work.
  A diagnostics export emits that file from a live corpus, and a merge script accumulates
  several instances' exports without ever resolving a disagreement automatically or
  counting an inherited verdict as corroboration — importing one backup into eight machines
  is one measurement seen eight times. The merge also reads its input straight out of an
  **all-diagnostics bundle** (`--from-bundle`), which already carries that export as a
  member, so bundles collected for some other reason are enough. It reads that one member
  by its exact name and never falls back to whatever else in the archive looks close: a
  bundle missing it, or one whose export member failed, is named with the reason recorded
  on that instance, because an overlay you believe rests on three instances and actually
  rests on two is worse than an error.
- **Newsletter links can become sources.** The sanitised external links in an imported
  `.eml` now produce `article_links` rows, so the citation-discovery funnel sees them — with
  the tracker-wrapped links whose destination could not be recovered deliberately excluded.
- **A prose gate at the ingest door.** A word-rich page of pure navigation chrome used to
  pass the thin-body filter and land in the corpus, where its menu items became *people* and
  its section list an *organisation*. The gate measures function-word density against the
  text's own language and near-zero sentence punctuation, is script-aware, and refuses to
  judge text it cannot read rather than dropping it.
- **A section front and an article can share a URL path.** The clean-up's calibration
  report proposed exactly four articles on a real corpus, and all four were false
  positives: `antiwar.com/news/?articleid=2504` and its siblings, flagged as *"section
  landing /news"*. A query string carrying `?articleid=` addresses one article — but
  `urlparse().path` discards the query, so an older CMS reached the section-landing rule
  looking exactly like a section front, and WordPress's own default permalink (`/?p=12345`)
  hit the homepage rule the same way. A parameter that reads as a record id now vetoes those
  two rules and only those two, narrowly enough that `?page=2` and `?tag=gaza` rescue
  nothing — because the direction of a mistake here is a quarantined real article.

- **The post-import screen says what changed.** It used to headline a cross-table row sum as
  "4,855,433 imported" — mentions, links and dates counted as articles. It now leads with
  articles, breaks the rest down by type, shows the corpus delta before and after, and names
  the work the import created (sources awaiting qualification, articles awaiting re-index).

### Throughput

Seventeen slices against the measured ceilings, following
[`docs/design/SCRAPING_10X_SCALING_STRATEGIES_2026-07-24.md`](design/SCRAPING_10X_SCALING_STRATEGIES_2026-07-24.md):
the housekeeping ride-alongs moved off the pass thread into their own priority-ordered lane
(a field box spent 52% of its time between passes); **crawling is on by default** as a
budgeted rung rather than a mode flip, so a feedless source is finally reachable without
abandoning conditional-GET economics; sitemap discovery landed; the robots and DNS caches
survive a restart; a fetch already going through a SOCKS proxy stops doing a pointless local
DNS resolve that also leaked which hosts were being read; keyword mentions insert in bulk;
and an in-memory dedup front skips the codec read for the ~90% of fetched articles that are
duplicates. The collector also **remembers**: a governor rebuilt at the top of every pass
re-learned the same memory ceiling for twenty-five hours on a 3.65 GiB box, so the learned
ceiling now persists across passes and restarts, relaxes on clean passes, and clears itself
on a machine that no longer needs it.

### Settings, restructured

Fifteen subtabs became **nine**. What was scattered configuration is grouped by what you are
actually doing: **Cards** is new and finally exposes all 37 Lead producers across their 8
families, each with a plain description and — where tunable — a stated **safe range** rather
than a silent clamp; **Advanced** is new and folds away the acquisition plumbing (Collect,
Sources, Keywords, the ~500-feed calendar catalogue, the statistics producers, and now
Diagnostics), loading each section only when you expand it, so a folded section never costs a
fetch. Shortcuts moved into General, Newsletters into Data & backup, the statistics *figures*
to Governments → Statistics where the data belongs, Offline map became **OpenStreetMap**, and
Leads went away entirely. Along the way: calendar feed verification became progressive (it
rides collection passes, never boot) with a capped re-check ladder so a feed is never retired
for good; a chip-contrast bug that failed WCAG AA on 16 of the 17 themes was measured and
fixed at the token level; and the AI tab was rebuilt around one card, one list and one toggle.
**The four prompts you read the output of** — summary, translation, synthesis and keyword
extraction — now ship in **all twelve interface languages**, so a non-English reader stops
getting English work back from the local model; your own prompt, if you write one, is still
used exactly as you wrote it.

### The analytics, recalibrated against a real corpus

The six delegated 2026-07-18 briefs, each written from a field export rather than a design:
Leads/card-system selection calibration (producers tuned at ~2k articles whose base rates
invert at 500k — boilerplate origins ranking as laundering, single-source as the *norm*,
a z-score of 5.85 on three articles) plus the convergence amendment and the **no-capped-figures
rule**: a displayed number is never a cap, and a cap that bounds which examples are listed
must never bound a reported total. Lemmatization is on by default after the preview was
reviewed on the live corpus. Entity families lost their furniture acronyms and gained
cross-script aliases and truthful kind filters. The groups layer got its naming ruling
(keyword → **group** → **super-group**), the circle grammar that marks the level everywhere,
honest group statistics with mandatory dominance disclosures, and a clickable concept map.

Beyond the briefs: charts stopped drawing a line across a period nothing was recorded in
(and `isFinite(null)` is `true`, so the obvious filter plots a published gap as a **zero** —
strictly worse than the bridged line it replaces); a channel facet that promised more
articles than clicking it delivered was making a stated equality false; a source auditor that
read `value > p90` flagged all 63 of a field corpus's "failing" sources on **one** bad article
in 1,992, because on a clean cohort p90 is 0 and the test degenerates to "greater than zero";
and the growth sentinel — the count substituted when there is no prior rate to divide by —
stopped being printed as a multiplication on all six surfaces that showed it, where it had
been ranking a raw volume of 5,701 above every measurable ratio.

### Governments and official statistics

The World Bank fetch **never paginated** — one request at `per_page=1000` against ~266
economies × ~65 years, discarding the page metadata that says how many pages there are, so
~94% of every indicator was silently missing. Statistical aggregates were being admitted as
countries (`XD` is "High income", not a country), which is now a classification with its own
surface — and those aggregates turn out to *be* the regional and world averages the roadmap
wanted. Added since: two countries side by side as a display and not a calculation; country
groups with published and computed lenses kept apart and several aggregation strategies shown
together, refusing outright to sum an intensive indicator; and each indicator×country series
stored as an ordinary corpus Article, which put ~9,800 series into search and trending.

### The rest

- **A recursive improvement loop** — a machine-readable KPI snapshot (`/api/diagnostics/kpi`),
  a differ that classifies improved/regressed/unchanged/not-measurable without blending them,
  and a standing protocol ([`docs/process/IMPROVEMENT_CYCLE.md`](process/IMPROVEMENT_CYCLE.md)).
- **The Bulletin** — a periodic document made from your corpus, described in full below.
- **The law vertical** — a merged world-wide catalog (225 sources / 162 jurisdictions,
  research-verified per row and registered with its verification tier), page chrome stripped
  before extraction (the stored body of the UK Data Protection Act was the site's search-form
  dropdown, which is why `PART` ×24 had become an *organisation*), longest-match place
  resolution so `\bireland\b` stops matching inside "Northern Ireland", a **CLML adapter**
  that reads legislation from the publisher's own XML into addressable provisions with three
  dates that cannot collapse, and a coverage diagnostic that reports
  tracked-against-*enumerated* using the source's own published count.
  The enumeration half is **not** built: every official portal is egress-blocked from the
  build sandbox, so the fixtures are hand-authored and labelled as such, and no endpoint was
  invented to fill the gap.
- **Browser verification** — a real Playwright `ui_walk` runner now **stands**
  ([`docs/audit/UI_CLICKTHROUGH_2026-08-13.md`](audit/UI_CLICKTHROUGH_2026-08-13.md)), re-runnable
  by any later session, and a matrix expansion followed
  ([2026-08-20](audit/UI_CLICKTHROUGH_2026-08-20.md)): all 17 themes, the Reader, a real import
  fixture, an a11y axis with axe-core vendored offline, and five of nine honesty-rule checks
  standing as automated instruments. Every stamp reads *Chromium-verified (remote sandbox),
  awaiting a human UX pass* — it is not the Gecko/AppVM bar, and it does not replace one.
- **Installing** — an **air-gapped Debian installer** (a bundle of wheels plus a pip that
  installs itself from one of them, so a machine with no network and no `ensurepip` can still
  create a venv), and a **Windows** installer and launcher that states plainly what it does
  not prove. Debian remains the supported target.
- **Storage** — every new corpus is created with `auto_vacuum=INCREMENTAL` and a **16 KiB
  page size**, after a bench on two live encrypted corpora: at 22 GB, 16K halves the
  index-window time, and the one shape 4K won at 3 GB *inverts* at 22 GB — it was a cache-fit
  artifact. SQLCipher cannot discover page size from a file, so the reopen path carries a
  verify-then-fallback ladder; existing corpora are untouched.
- **Installing the local AI without starting the collector** — a third network state between
  offline and online. `POST /api/system/network` cleared the kill switch *and* started the
  scheduler in one act, so "let me install vLLM" also meant "and begin contacting every source
  I have". A consented **egress window** keeps the kill switch engaged — all ~75 of its call
  sites keep refusing unchanged — and exempts only the gates that name the AI-install purpose,
  on the one thread performing that request. An early version lifted the socket backstop
  process-wide, on the reasoning that every fetch path checks the kill switch itself, which
  turned out to be false for the source-preflight sweep: it reaches the network through
  `EthicalFetcher`'s side doors, so the backstop had been its only protection. Both halves are
  fixed and pinned. What is **not** claimed: the window does not restrict which hosts the
  installer contacts — pip, Hugging Face and Ollama's daemon are child processes an in-process
  socket patch cannot see — and those downloads do not use your proxy or Tor. The consent
  dialog says exactly that, in the same breath as the guarantee.

### The Bulletin — a periodic document made from your corpus

Settings → Advanced → *Bulletin* builds a report over one closed period — a day, a week, a
month, up to a year — and it is the record rather than a summary of one: exact counts, each
with the method that produced it. It opens by stating its own lens, because a figure about a
corpus is not a figure about the world: how many sources actually contributed, what share the
largest three carried, the language and country split, and how many of the period's days saw
any ingest at all. Eight sections follow — what rose, which channel carried a concept first
(ties reported as ties, never broken), local coverage beside international coverage of the
same country, topics, changes to tracked laws and Wikipedia pages, provider-declared alerts,
the same calendar days in earlier years, and the Lead cards. Each prints the window it
*actually* used, so a fourteen-day number in a seven-day edition is visible rather than
discovered later, and everything the period could not see — quarantined articles, mentions
carrying no date, an unfinished re-index — is counted at the end instead of quietly dropped.

**A local model can narrate it, and the layer comes off cleanly.** With narration on, each
story cluster gains a paragraph — and every sentence is checked against the article text the
model was shown, then dropped if it names a figure or an entity that is not there. A paragraph
that lost sentences says so. A story whose sentences all failed falls back to the deterministic
counts and is deliberately *not* labelled AI-derived: calling the app's own arithmetic a
model's work would be a fabricated attribution in the other direction. Model sentences are
marked beside the prose, not once in a footer.

**What leaves the machine is chosen, and says what it is.** Nothing publishes itself —
automation reaches a draft and stops, because you are the byline. The review screen shows each
sentence's verdict and lets you exclude a section or a story; excluding one *re-renders* from
the saved record rather than editing the output, so a published number is always a number the
record contains, and the document states that it is a selection ("1 of 3 sections") so a
reader is never handed an omission they cannot see. The report downloads with an annexes
bundle — one file per cited article, where the report's `[0007]` and `..._Article_0007.md` are
guaranteed to be the same article. Published output carries **external** links only: a local
article id means a different article on someone else's install. The HTML is entirely
self-contained — no stylesheet, font, script or image fetched from anywhere — because a shared
document that phones home would tell its recipient's network what you read. An owner-only
evidence archive can carry every article a figure was computed over, so the counts can be
recomputed rather than trusted; it is plaintext leaving an encrypted store, and it says so
before it is written.

**It is written in your interface language** — 11 locales, mechanically verified complete. A
missing translation renders in English *and is reported*; a translation whose placeholders no
longer match its sentence is refused rather than printed with a stray brace; and entries merely
copied from the English are counted apart, so a catalog of copies cannot report itself
finished. Design of record:
[`docs/design/BULLETIN_DESIGN_2026-07-31.md`](design/BULLETIN_DESIGN_2026-07-31.md).

**The hardware gate covers the narration, not the document (2026-09-07).** It used to deny a
GPU-less machine even the deterministic report, which was one constant and an open question; the
question is answered and the constant is flipped. The availability check now returns **two**
verdicts rather than one — whether the document can be built, and whether the model can narrate
it — because below the bar those are opposite answers and one key could not honestly carry both.
So a machine with no GPU gets Layer A in full and is told plainly that narration is what its
hardware cannot do.

**Narration is a resumable background job (2026-09-07).** It used to run inside the generate
request, which is right for a bounded number of stories and wrong for a long one. Each narrated
unit is now written back into the saved record with a cursor beside it, so an interrupted run
loses at most the paragraph in flight and what is on disk is always a real edition with fewer
paragraphs; picking it up again resumes by default, and restarting is the destructive reading you
have to ask for. A dead model does not quietly become a finished document: an outage never
advances the cursor, and a run that cannot reach the backend ten times in a row **fails** rather
than reporting itself complete over a document of templates.

**An export says what a reader of it could see.** Before an evidence archive or an annexes bundle
leaves the machine, the review screen lists — per artifact, measured against the exact articles
that export carries — what someone opening the file would learn: which sources and domains, how
many articles and what share of the corpus, newsletter subject lines, timestamps and time zone,
the app version, the signing key, and whether publishers' full text is inside. Each item is
three-valued, not two: measured-present, measured-absent, or **not measured** — an item nobody
checked publishes no count at all, because an unknown reported as an all-clear is exactly the
fabricated reassurance this app refuses. The same list travels inside both ZIPs.

**Not claimed:** the card section is the one part of the document whose figures are not all the
period's. Card producers are being converted to accept the period's end; five of thirty-seven do
today, so each card states which window its figures actually came from rather than the section
carrying one verdict that would be true of only part of it. And whether redistributing a
publisher's full text in the annexes bundle is the operator's to do is a question about each
publisher's terms — the export list states that the text is there and deliberately stops.

### Still on the board, not in this release

- **The Observatory** — the corpus-as-night-sky exploration tab. Its data spine shipped
  (the domain scaffold field and the universe/galaxy endpoint); the `ooSky` canvas renderer
  did not, and is gated on a maintainer click-through. Design of record:
  [`docs/design/OBSERVATORY_DESIGN.md`](design/OBSERVATORY_DESIGN.md).
- **A committed full import that re-checks every source** — moved to `0.4` and **required**
  there, not merely deferred. Every restore validated so far ran uncommitted, which is a
  self-restore where every row reads as a duplicate; the committed write path at ~1M articles
  has not been exercised in the field. The gate's §5 records what it must demonstrate.
- **A multi-day (≥72 h) collector soak** — moved to `0.4` and **required** there. The
  instrumentation exists and the last real reading (~22 h, 61 passes) showed no climb, but
  22 hours is not multi-day, so memory across days at release scale is **unmeasured** rather
  than merely unreported.
- **Diagnostics on the ~1M-article instance** — the scale bar was withdrawn to ~1M in July
  because the app's throughput could not reach 5M, and withdrawn again on 2026-08-23 because
  the ~1M instance is not the machine this release ships against. `0.3`'s diagnostics evidence
  is therefore read **at 40,260 articles**, and anything that only appears an order of
  magnitude higher is unmeasured rather than measured-and-fine. Both bars return when the
  throughput work does; the ~1M run is required in `0.4`.
- **The article clean-up** — the criteria are proposed and the machinery ships, but the pass
  has not been executed. Tier A (8 listing pages, corroborated) awaits sign-off; Tier B (451
  index pages that clear the ≥100-word body guard, the population the clean-up is actually
  for) awaits a prose measurement nobody has taken, and is deliberately not proposed without
  one.

## 0.2.0 — data safety at scale (the `0.2` cycle, version set 2026-07-10)

The `0.2` cycle re-engineers the app to survive **large corpora** — a live multi-day run
reached ~100–130 GB. Shipped so far: a streaming, bounded-RAM, resumable, verifiable
backup/restore engine (`oo-volumes-2` — no plaintext corpus snapshot, incremental
changed-volume re-emit); the collector out-of-memory root-cause fix (pass recycling + an
RSS memory guard + inter-pass WAL checkpoints); unlock-at-scale instrumentation; and a
synthetic-corpus scale-test harness. **Tagged `v0.2.0`** after the maintainer's
live-corpus validation of the P0 scale set via the in-app push-button P0 validation job
(see [`docs/product/SCALE_ROADMAP.md`](product/SCALE_ROADMAP.md) and
[`docs/product/P0_VALIDATION_RUNBOOK.md`](product/P0_VALIDATION_RUNBOOK.md)).

- **Backup at scale, rebuilt (`oo-volumes-2`).** The large-corpus backup no longer
  materialises the whole corpus twice (a plaintext snapshot + a zip) before writing a
  volume — the OOM-on-the-save-path a 100 GB field run hit. It streams each member
  directly into independently-authenticated encrypted volumes with bounded RAM end to
  end (including banded Reed–Solomon parity), never decrypts the corpus at backup time,
  re-emits only changed volumes on a refresh, resumes an interrupted run, and verifies
  the signed manifest + every volume checksum. Restore streams member-by-member,
  disk-preflights staging, and hands the artifact to the unchanged additive-only merge.
- **The collector out-of-memory fix.** A 21.6-hour continuous crawl pass grew RSS past
  the VM's RAM and was OOM-killed. Passes now recycle on a time budget, an RSS memory
  guard pauses collection (never kills it) under measured memory pressure, and the WAL
  is checkpoint-truncated between passes — flat RSS across recycled passes, soak-verified.
- **Unlock at scale, root-caused.** Boot ran the FTS5 `'rebuild'` — a corpus-scaled
  encrypted-page re-read — unconditionally on *every* unlock; the sync triggers already
  maintain the index, so it now rebuilds only when needed. Measured on a 112k-article /
  2.7 GB encrypted synthetic corpus: 28.6 s → 0.002 s per boot. Per-phase unlock timing
  is instrumented so any long phase is visible and honest.
- **Snappiness under load.** The heavy read endpoints gained bounded concurrency, request
  single-flighting and server-side deadlines so a burst of polls can no longer spiral into
  a freeze; the keyword-daily rollup now serves windowed trends by default and rebuilds on
  corpus change instead of scanning the mentions table live.
- **A synthetic-corpus scale harness + storage forensics.** A generator + benchmark runner
  reproduces the scale behaviours in-dev (GAMMA), and session forensics + an itemised
  storage-footprint report name what the on-disk gigabytes actually are (database triple,
  wiki dumps, OSM regions, staging, and the external Ollama model store).
- **Push-button P0 data-safety validation.** The live-corpus acceptance run is now one
  in-app job (Settings → Diagnostics): it drives the real backup engine against your
  corpus, verifies it, probes a staged restore + a dry-run merge preview (your live corpus
  is never replaced or deleted — the restore preview never writes it), and reads the unlock + collector instrumentation into
  one report with a per-check verdict — measurements only, no score, never a fabricated
  pass. Procedure: [`docs/product/P0_VALIDATION_RUNBOOK.md`](product/P0_VALIDATION_RUNBOOK.md).
- **Offline word segmentation for zh/ja/th.** An optional `[segmentation]` extra
  (jieba/janome/pythainlp, pure-local, dictionaries in-wheel) turns whole-sentence CJK/Thai
  keyword junk into real recurring words; a core install stays byte-identical (graceful
  degrade). Korean + Marathi join the managed languages with vendored stoplists.
- **Backup & diagnostics UX truth-telling.** Backup UI reads job state as truth (honest
  paused-state label, verify/pause-resume wiring); the "all diagnostics" export runs as a
  cancellable background job instead of freezing the app on a large corpus.
- **De-US-centring + honesty riders.** Transnational bodies get an honest "Global" region;
  discovery filters CDN/analytics/boilerplate + social noise from candidate sources; opt-in
  local-LLM language detection is surfaced as a third, clearly labelled "AI-derived ·
  unreliable" provenance class that never overwrites an asserted language.
- **Seamless install on Debian/Ubuntu/Tails.** When the stdlib `venv`/`ensurepip` module is
  missing (it ships in a separate apt package that Tails and minimal Debian don't preinstall),
  the installer now installs it **automatically** instead of stopping with a manual command —
  seamless on Tails, where it explains that this needs an administration password and a Tor
  connection, and is honest that Tails ships Python 3.11 and that apt packages are amnesic
  unless persisted (Persistent Storage → Additional Software). It never hangs on an
  unanswerable sudo prompt (CI / `--unattended` / no TTY), refuses to claim success if
  `ensurepip` is still missing afterwards, and can be opted out with `OO_NO_APT=1`.
- **Housekeeping.** The FRED OECD share-price index ids were corrected to 2-letter ISO
  (the indices board was empty on most continents), Hungarian + Persian relative-day words
  and robots-dead default calendar feeds were fixed, the roadmap was consolidated to one
  board, and spent session briefs / release plans were archived.

## 0.1.0 — deeper sense-making (the 0.09 cycle, released 2026-07-02)

The `0.09` cycle delivered its slate (the `0.08` cycle below shipped in full):
space-time convergence detection + the watch-rule attention engine, SQLCipher
at-rest encryption with the additive-only + volumes+parity backup redesign, the
corpora/analysis-window system, the omnibar global-search rework, agenda views +
catalog depth, the ooMap world map, local AI (Settings → AI), newsletter import,
official statistics with vintages, and a large slice of the i18n long tail — and
ships as **0.1.0**, the first alpha. Known accepted limits are recorded in
[`docs/archive/releases/RELEASE_0.1_PLAN.md`](archive/releases/RELEASE_0.1_PLAN.md) §4; the row-by-row
release gate is [`docs/archive/releases/RELEASE_0.1_RC_GATE.md`](archive/releases/RELEASE_0.1_RC_GATE.md).
See [`docs/FUTURE_DEVELOPMENTS.md`](FUTURE_DEVELOPMENTS.md) for what comes next.

- **The world map, rebuilt: a choropleth you can read — with the temporal map
  folded in.** The old dot-only "temporal map" is retired into one universal map
  component (`ooMap`, the map sibling of `ooChart`/`ooSubtabs`) that now fills the
  content area. Countries are **coloured by a measured dimension** on a theme-aware
  scale — **sources**, **articles**, **keyword mentions**, or **mean tone** —
  switchable from a picker *inside* the map, with zoom/pan/legend controls overlaid
  Google-Maps-style. Granularity toggles between **country** and **continent**
  aggregation (a weighted mean for tone, never a mean-of-means), and a **Places**
  overlay plots the corpus's *mentioned* places as a distinct deduced layer. The
  space-time **Signals** layer and its **time slider** live inside the same map now,
  so nothing from the temporal map is lost. Honesty is built in: a country with no
  data shows a **"no data" hatch** (never a guessed colour), sentiment rides a
  **diverging** scale with the VADER-English-only caveat and an `n=` count, unlocated
  data is bucketed and stated, and country/continent names localise ×12 (via the
  browser's own CLDR for the ~200 territories). Counts only — no composite scores.

- **One Export, one Import.** All the scattered backup and import surfaces collapsed
  into two buttons in Settings → Data & backup: **Export / Back up…** opens one dialog
  that inventories what you have (corpus · LLM models · offline maps · Wikipedia dumps,
  with real counts and sizes), takes a destination folder and a passphrase, and streams
  the encrypted volumes + parity plus the large public blobs; **Import…** scans a folder,
  shows what it found (a volume backup, large data, newsletters, models) and restores it
  **additively** — nothing you already have is ever overwritten. The old standalone
  panels and the ~2 GiB-capped single-file backup *create* were retired (the legacy
  single-file *restore* stays for migrating old archives). The dialogs' consent wording
  (no-recovery passphrase, additive restore) ships in all 12 languages.

- **Big backups that survive corruption: volumes + parity.** A journalist's corpus
  can outgrow a single file — and the encrypted-backup path relied on **one
  AES-GCM call**, which hard-caps at ~2 GiB, so at a multi-GB corpus a backup
  simply **failed** ("data too long"). The large encrypted backup is now a **set of
  independently-authenticated <600 MB volumes** plus a signed manifest, written with
  a **streaming** cipher (no whole-archive-in-RAM, no size cap) so a truncated,
  reordered or extended stream fails authentication instead of yielding a half-good
  archive. On top of the volumes, **Reed-Solomon erasure parity** lets **any few
  lost or corrupt volumes be rebuilt exactly** — including a corpus volume, so a
  monolithic encrypted database genuinely survives partial corruption. Every rebuilt
  volume is re-checked against its manifest hash before it's trusted; parity needs
  numpy (the analysis extra) and degrades *loudly* to volumes-only when it's absent,
  never a silent partial restore. Reachable from Settings → Data & backup as a
  cancellable, resumable job.

- **Back up your maps, models and Wikipedia dumps to a folder or drive.** Public,
  re-downloadable blobs (offline-map regions, Ollama models, Wikipedia dumps) are
  far too large to ride the encrypted single-file backup — so a new **large-data
  backup** streams them file-by-file into a destination folder you pick (e.g. an
  external drive), with a manifest, **checksum dedup** (an unchanged blob is never
  re-copied), atomic writes, and a free-space preflight. Restore copies them back
  **additively** (skip-if-present, never overwriting a differing local file), and
  only *finished* downloads are ever included. It runs as a pausable, resumable
  task-manager job. These blobs are copied **as-is** (not whole-file re-encrypted —
  that's what makes 100 GB feasible); your private corpus stays in the encrypted
  backup.

- **Choose exactly what to back up and what to restore.** The full-backup and
  restore panels gained a **"What to back up / restore"** fieldset — keep or exclude
  **imported newsletters**, point to the separate models/large-data backups — so you
  can, for example, back up a curated corpus *without* a batch of faulty `.eml`
  imports and re-import clean ones later (restore is additive, so leaving the bad
  ones out is the way to replace them). Local LLM models also get their own separate
  `.oomodels` backup with checksum dedup, so a restore never re-pulls multi-GB
  models. And a **"Remove imported newsletters"** maintenance action deletes exactly
  the newsletter/mailbox articles (and every dependent row, including the search
  index) from the *live* corpus, leaving the source rows so a clean re-import
  re-attaches.

- **Import a whole folder of newsletters — as a pausable job.** The `.eml` importer
  now scales to a folder of tens of GB: instead of a browser upload capped at ~1,000
  files, a **server-side folder-import job** walks the tree in bounded chunks,
  commits in **batches** (not one fsync per message — much faster on a big folder),
  shows honest progress + a rule-of-three ETA, appears in the task manager, and can
  be **paused and resumed** — with an on-disk cursor so a resume survives an app
  restart instead of rescanning from zero. Every message still goes through the same
  anonymise-at-ingest path (recipient never stored, tracking links de-toxed and never
  followed), and content-cleanup now strips leaked CSS/JS/comments and decodes HTML
  entities from the stored body.

- **Settings → AI: install Ollama, queue model downloads, tune the prompts.** The
  read-only "Models" panel became a full **AI** subtab. When Ollama is absent it can
  now **download, verify and run the official installer** — the long-standing "we
  can't fabricate a per-OS checksum" blocker is gone because GitHub's releases API
  **attests a SHA-256 digest per asset**, so the app verifies the script against that
  attestation and *refuses to run* on a mismatch or when no digest is attested;
  elevation is explicit (it runs only with passwordless privilege, else it shows you
  the exact verified `sudo sh …` command). Model pulls are now a **queue** — one at a
  time, the rest wait, each cancellable — with a downloads section showing real byte
  progress. You can **edit the built-in prompts** (summary, translate, synthesis, and
  the AI-keyword extractor) and define your own **custom extractors** (a managed list
  of prompts, runnable on demand or on ingest), whose results are stored separately
  and always labelled **"AI-derived — unreliable,"** never fed into the trusted
  keyword index. Pulls and installs egress over clearnet via the Ollama process
  (disclosed at consent) and are refused under airplane mode.

- **Read, summarise, translate — and synthesise many articles.** The offline reader
  gained **Summary** and **Translation** tabs (the latest result plus every earlier
  one, with a generate-now control and a target-language picker), and **bulk
  Summarize-all / Translate-all** runs over a whole matched set as a client-side
  **queue** (one at a time, per-job cancel) that skips articles already in the target
  language. Every result carries its full provenance — the exact prompt text and
  model — and none of it is ever keyword-indexed. **Synthesis** moved out of a
  cramped card into a proper window with a **transparent selection step** (you see
  and pick which articles are included), per-claim citations, single-source flags,
  and export to Markdown / a standalone page; it and the summaries write in the UI
  language.

- **Re-indexing your corpus is a background job you can pause.** The whole-corpus
  re-index (Settings → *Clean up keywords* / *Re-index the whole corpus*) moved off
  the browser (where closing the tab restarted it from article 0) into a **backend
  job** with an on-disk cursor, so it survives a tab close or app restart and
  **resumes from where it stopped**, and it appears in the task manager with
  pause/resume. *Clean up keywords* now runs a **keyword-only** pass (skipping the
  date/place/entity and sentiment work — about ⅔ less work) and reconciles each
  keyword's language to its **signature-majority**, fixing the first-write-wins
  language tags; commits batch for speed with a per-article fallback so a transient
  lock never drops an article, and an FTS `optimize` runs after a bulk pass.

- **Cleaner keywords across 18 languages.** The keyword engine leaked function words
  in space-segmented languages; it now ships **full stopword lists (stopwords-iso)
  for 18 managed languages**, adds temporal-deictic adverbs (yesterday / gestern /
  вчера / mañana …) and platform furniture (podcast/newsletter/cookies), and a new
  **open-class detector** (`analyze_keyword_log.py --generic-terms`) surfaces
  corpus-ubiquitous words as *candidates for review* — proposed to a human, never
  auto-swept, because adjectives and common nouns are dual-use (health/policy are
  topics *and* noise). The two channels are honest about collisions: a language-scoped
  list can't hide a word in another language, while a globalised one is
  collision-checked. Junk clears on the next re-index.

- **Keywords now show their translation.** A reader once saw top keywords in Arabic
  they couldn't read; the engine's answer is to **translate, never blind** — every
  keyword is shown regardless of language **with its translation** (`original →
  translation`), which also surfaces trans-language concepts. Translations come from
  **verified Wikidata-QID rings** (hundreds of concept rings, generated on a networked
  machine and *hand-vetted* — mis-resolved journals/bands/place-names dropped) with a
  clearly-flagged local-LLM fallback for keywords in no ring. Rings bind into keyword
  families and super-groups, and a durable **concept super-group** scaffold gives
  each umbrella concept cross-language reach by construction.

- **Better search ranking — and a way to measure it honestly.** Full-text search now
  ranks with **BM25F**, weighting a **title** match above a body match (reversible —
  equal weights reproduce the old ranking). To keep quality changes evidence-based
  rather than guessed, a native **IR-evaluation harness** (nDCG / MRR / Recall / MAP,
  reported per-language and per-axis, never one blended score) can score the live
  search against a **graded gold set** you supply, and A/B two weight sets — runnable
  from the Diagnostics panel or a documented gold-set file. Conflation changes report
  their recall gain and precision change *separately*, with the example sets, never
  merged.

- **Drill your corpus by who, where and when.** The analysis window's When/Where/Who
  subtab became a **facet surface**: people, organisations, places and a new **by-year
  temporal facet** render as clickable chips (counts only), and clicking a value
  **drills** — spawning a refined analysis window over exactly the articles that
  mention that entity, place or year. It reads the article-indexed mention tables
  (never the slow keyword→articles join), stays deduced-never-confirmed, and adds no
  score.

- **Lead cards now flip — and "cards" are "Leads."** A briefing card is a sourced,
  caveated *prompt to investigate*, so the user-facing name is now **Lead** (earlier
  entries in this changelog call them "cards"). Each Lead is a **two-sided flip
  card**: the front is the lead at a glance, and one click reveals the back — the
  **caveat** (right beside the "Open corpus" action, so you read the warning as you go
  to explore), the method, the "why am I seeing this," and the evidence. The caveat
  stays informed-consent-by-layering: it's in the DOM by default, revealed by a flip,
  never hidden behind a toggle.

- **Eight experimental interfaces (Settings → GUIs).** An opt-in sandbox gallery
  offers **eight alternative skins** of the same app — Aurora, Atlas, Command, Field,
  Focus, Terminal, Canvas, Editorial — switchable live. Each is a scoped skin over the
  one render logic (so no functionality is lost), inherits the active theme, and
  **preserves every ethical guarantee by construction**: caveats visible, the one
  network-consent popup, no scores, no outbound resources (the only JS dependency,
  Alpine, is vendored locally and checksum-pinned — never a CDN). The long per-interface
  rationale is in `docs/product/GUI_ALTERNATIVES.md`.

- **A more balanced source catalog, with honest channel labels.** **224
  live-verified non-English sources** were added toward a real language/region
  equilibrium (no mono-stance region, managed languages only, all enabled off for
  review), and in-app **Wikidata source discovery** proposes further candidates
  (`enabled:false`, for you to review). Separately, each source now carries a
  **content-provenance channel** — *newsletter*, *news*, *web-article*, *wiki*,
  *statistics*, … — an **asserted fact** the ingest path knows, **never a credibility
  judgement**. That fixed a real mislabel: imported newsletters had defaulted to
  "news" across every facet and reading-diet view; they now correctly read
  "newsletter."

- **Optional in-memory rollups for a snappier Insights on a big corpus.** The
  windowed keyword aggregations that froze Insights on a large corpus can now be
  served from a **process-lifetime in-memory rollup** — **off by default**
  (`OO_COLUMNAR_SERVE=1`), built once in the background, safe by construction (any
  problem falls back to the identical live query), and never a plaintext file (the
  encrypted store stays the source of truth). It's honest about what it serves (a
  `basis` disclosure with the source and as-of). The *persisted* encrypted rollup
  remains blocked on bundling per-OS crypto binaries — verified, not fabricated:
  DuckDB ≥1.4 was tested and still refuses a securely-encrypted write without the
  OpenSSL extension.

- **Field-hardening from the live tests.** A cluster of reliability and honesty
  fixes: airplane mode is now a **socket-level guarantee** — a process-wide guard
  wraps the socket layer so, while the kill switch is engaged, *any* non-loopback
  connection is refused **before** the real socket call, so no missed call site or
  third-party library can egress (loopback and Unix sockets always pass; transparent
  while online). A malformed IPv6 URL in a scraped page no longer aborts an article's
  whole link-extraction (one bad `href` is skipped, the good links kept). The idle
  **polling storm** was tamed (vitals back off to a 6 s chip-only cadence when the
  panel is closed). The **`/favicon.ico` 404** on every page is gone (the brand eye is
  served and declared). And several Home **Leads that lost their corpus on click** now
  carry their exact article set, so clicking opens precisely the articles the Lead was
  built from.

- **Official statistics, with honest provenance and revisions.** Settings → *Statistics*
  now fetches published figures from documented machine endpoints (the World Bank API and
  Eurostat SDMX) and stores each one with its full provenance and a first-class **vintage** —
  a re-fetch later is a *new* row, never an overwrite, so revisions are preserved as evidence.
  Producers are shown **side by side and never averaged**, and a *Triangulate* view flags any
  cell that mixes incomparable units, seasonal adjustment or base years. Every figure you
  fetch is **tracked for auto-refresh** (a periodic re-fetch that captures new vintages while
  you are online; disable or remove any you don't want). No score is ever computed; the fetch
  is refused under airplane mode.
- **Watches — save a condition, get a Lead when it matches.** Insights → *Watches* lets you
  save a search the app keeps an eye on: when your corpus gains enough *new* articles matching
  it (your own threshold, within a recent window), it fires a **watch** Lead card on Home and
  records it in the watch's history (open the exact article set in one click). Entirely
  local — no notifications, no network, no escalation: a watch is a prompt to read, never a
  verdict or a score. On by default; you can enable/disable/edit/delete each one.
- **Two new manipulation-pattern Leads — naming a shape, never a verdict.** Home can now
  surface two structural patterns in your own corpus. **Source laundering**: when many
  *distinct* sources all cite the same single origin, the apparent corroboration traces to one
  source wearing many hats (independence is measured by distinct sources, not article count;
  social/storefront links are excluded). **Recycled claim**: when a recent article is
  near-identical to a much *older* one, the same text has resurfaced after lying dormant (the
  trigger is a measured time gap, and a single source recycling its own evergreen is flagged as
  such). Both reuse the proven citation-graph and near-duplicate tools — no AI, no score — and
  state the innocent explanation beside the pattern (a widely-cited primary source, or an
  anniversary/evergreen re-run, looks identical). Each opens the exact article set in one click.
- **Pull newsletters live from a mailbox (IMAP/POP3).** Settings → *Newsletters* can now pull
  newsletters directly from a mailbox instead of exporting `.eml` files one at a time. Every
  message goes through the same **anonymise-at-ingest** path as the file import — the recipient
  is never stored, no raw message is retained, and tracking links are de-toxed and **never
  followed** (so a pull can never reveal that you opened or clicked). It's a consented network
  action: refused under airplane mode, connecting over TLS to your provider (your IP is visible
  to them, like any email client — not via Tor), with credentials used for the one fetch and
  never stored.
- **Uninstall now has modes — and offers a backup first.** Settings → Safety → *Uninstall*
  lets you choose **Minimal** (remove the program, keep the app folder and your data),
  **Full** (also delete the app folder, data still kept), **Secure** (also wipe your data
  and keys), or **Customize** (tick exactly what to remove). Before a screen shows you the
  exact paths that will be removed, and the destructive modes offer **“Download a backup
  first.”** Secure is honest about its limit: an overwrite can’t guarantee erasure on
  SSD/flash/copy-on-write disks — the real protection is that your corpus was encrypted and
  the key is destroyed. A short uninstall log is written to your home folder so you can
  confirm what happened. The shutdown is also quieter now (no scary database-teardown lines).
- **The keyword log is now a small per-language archive.** On a large corpus the keyword
  diagnostics log had grown to ~20 MB — awkward to share. **Download keyword log** now
  produces a **`.zip` split per language** (a `summary.json` of the corpus-wide structures
  plus one `keywords/<lang>.json` per language), which compresses to a few MB and is **kept
  under 20 MB** — if it ever would exceed that, the lowest-mention keywords are trimmed *per
  language* (so no language is squeezed out) and the manifest says exactly what was dropped.
  Every keyword's data is unchanged; nothing is scored.
- **A date-extraction diagnostics log, to help make extraction better.** Settings →
  Diagnostics has a new **Download date-extraction log (.json)** button. For a bounded sample
  of your articles it shows, side by side, the dates the extractor *found* and the date-like
  text it *skipped* — plus coverage broken down by language (so a language the extractor has
  no month names for stands out immediately). Like the other diagnostics it's generated only
  when you click, stays on your machine, and is never transmitted; share it if you'd like to
  help improve the extractor. Counts and bounded samples only, no scores.
- **The dates a story is *about* are now caught as you collect.** Date extraction already
  ran automatically at ingest, but it was only catching fully-spelled-out dates and quietly
  missing the way news actually writes time — "yesterday", "on Tuesday", "11 September" (no
  year), and non-English numeric dates like `11/06/2026`. It now resolves those against the
  article's own publication date and language at ingest, so the reader, the date filter and
  the agenda's deduced-events all see the fuller set. Every extracted date stays a
  **candidate you can confirm or reject**, shown with the exact snippet it came from — still
  no bare years, still never invented.
- **Set a download speed, not a worker count — the bandwidth-governed collector.**
  Settings → Collect now offers a **collection-speed slider** (a download-rate target in
  kbps) with a **“Maximum”** end-stop and a live **“Now: X kbps”** readout. Behind it, a
  bandwidth governor raises or lowers how many sources are fetched at once to approach
  your target — always across **different** sites, never hammering one (robots.txt and
  per-host rate limits are unchanged) — and **backs off automatically** when the CPU,
  memory or the encrypted database become the limit. The default now targets **≥ 500
  kbps** out of the box. A new **collection-performance log** (in the debug bundle)
  records the real download rate, in-flight fetches, writer-gate contention and CPU/
  memory each second, and classifies the limiting factor at the end of each pass, so a
  slow collection has an honest, shareable explanation. *A target is best-effort, not a
  guarantee — real speed is bounded by the sources, your connection (much lower over
  Tor), your CPU and the single encrypted writer.*
- **More sources now carry their country.** Hundreds of catalog sources stated their
  country only in their title (e.g. *TASS (Russia)*, *El País (Spain)*, *The Indian Express*)
  but left the structured field blank, so they were invisible to every geographic view. We
  promoted those titles into the real `country` field and added a hand-reviewed pass for
  national outlets, agencies, governments and institutions — lifting coverage across
  under-represented places (Dominica, Grenada, the Marshall Islands, Ethiopia, Ghana, Kenya,
  Qatar and more), with **zero US sources added**. The seeder now honours the
  *Name (Country)* convention automatically. We deliberately leave a source's country
  **blank rather than guess wrong**: a title that names a *topic* (*German History*,
  *Greek History Podcast*), a *language edition* (*Kyodo News (English)* is Japanese), an
  *international* body, or a place an org is merely named after (the US-based *German
  Marshall Fund*) is never mistaken for an origin — a wrong country is worse than none.
- **See a commodity's price next to your coverage of it.** Open a commodity from the
  Markets board (its title or **Analyse ↗**) and the analysis window now offers a **Price**
  tab that lays the **price curve over your corpus's coverage timeline** for that topic —
  each on its own labelled axis, on a shared time line, so you can see *when* coverage rose
  or fell around price moves. It says plainly that this is **co-occurrence in your corpus,
  never causation**, and it never invents a shared scale or a hidden score.
- **A "Trending now" glance on Home.** Home now shows the **past-week rising keywords** at a
  glance, each with a small honest chart, and a click opens that keyword's full analysis
  ("More in Insights →" jumps to the complete Trends view). It's a launchpad, not a new
  number — every item links to where the real detail lives, the rising measure is the plain
  recent-vs-earlier rate (never a score), and the panel simply stays hidden until there's
  something trending.
- **Manage every download from the task manager.** The task-manager window's controls now
  cover **offline-map (OpenStreetMap) region downloads** as well as Wikipedia dumps — pause,
  reorder in the queue, and a new **Resume** for any paused or failed download (resuming
  asks the one network-consent prompt first, since it reopens a connection). Progress shows
  the real bytes and percent; a download rate/ETA is deliberately *not* shown until the
  download itself reports one (no guessed numbers).
- **Zoom into a trend.** Each sparkline in the Insights → Trends "past 24h / week / month"
  panel now has a **maximize** control that opens that keyword's daily series as a full
  interactive chart (zoom, pan, hover-readout) in a dialog — the same honest chart toolkit
  used across the app (it draws bars, not a fake curve, when there are few data points).
- **Read and analyse an article in one place — reader tabs.** The offline article reader
  now opens with a tab bar: **Read · Keywords · Sentiment · Related · Links**. Reading,
  related articles, and the links the article cites are there as before; two new tabs
  analyse just that one article — its top **keywords** (by how often each is mentioned)
  and its **tone** (shown with the honest note that the tone method is English-only, so
  non-English scores are unreliable). Everything stays local, and the analysis tabs load
  only when you open them.
- **Honest "collecting" status in airplane mode.** When you switch airplane mode on while
  a background collection pass is running, the top-bar activity chip now clearly reads
  **"Collecting paused…" in red** (the same colour as the engaged airplane button) with the
  spinner stopped — it can no longer briefly keep showing the green "Collecting…" after the
  network is cut. The chip follows the real collector state by construction, never a
  fabricated one.
- **Two monoliths decomposed (audit PR H — no behaviour change).** The single-page UI
  shed its giant inline blocks: the CSS and JavaScript now live in cached
  `/static/app.css` and `/static/app.js` (a classic script loaded at the same point, so
  the UI behaves identically), shrinking `index.html` from ~9,700 to ~1,680 lines. The
  extraction is reversal-verified — re-inlining reproduces the original byte-for-byte.
  On the backend, every API router registration moved out of `main.py` into a single
  `src/api/_wiring.py:wire(app)` helper; the served API route set is **proven
  byte-for-byte identical**. The externalised assets serve with explicit
  `text/javascript`/`text/css` types on every platform. (Still to come, since they need
  a headless browser or are deeply coupled: converting inline event handlers to
  `addEventListener` + a stricter CSP, and extracting the metrics/CORS setup.)
- **Accessibility + a calmer poll (audit PR G).** Charts now expose a **text
  alternative** for screen readers — every chart carries `role="img"` with a
  translated summary (series, point count, date range, value range) plus a
  visually-hidden data table of the actual points. The always-on background polls
  (network state, collection activity) now use **adaptive idle backoff**: they refresh
  quickly while something is changing and slow down when the app is idle (and pause
  when the tab is hidden), cutting the idle polling load on the encrypted database
  while live state stays fresh via the scheduler/airplane push updates. (Toasts and
  the task-manager/command-palette dialogs already announced and trapped focus.)
- **Deeper test coverage (audit PR F).** Three new unit-isolated test files pin
  previously thinly-tested logic directly (not only via the heavy subprocess torture
  harness): the **backup-merge engine** (FK remap, bit-level dedup, conflict-keeps-local
  -and-reports-both, merge provenance), **every briefing producer's card shape** (valid
  fields/bucket, serialisable, no composite-score key), and the **background
  scheduler's** continuous/idle loop, run-now non-overlap and failure isolation (driven
  by events, not timing). The feed-backoff timing tests gained a skip-when-inconclusive
  guard so a pathologically slow CI box can't redden the absolute-seconds bound while
  the backoff logic stays asserted.
- **`reliability_score` honesty guard (audit PR E).** The per-source
  `reliability_score` (1–10) is **operator-set provenance** — a value *you* assign,
  never a quality verdict the app computes. It's now documented in
  [ETHICS.md](ETHICS.md) as the one intentional exemption to the no-composite-score
  rule, labelled **"operator-set, not computed"** in the UI (with the full
  explanation in the hover, ×12 locales), and locked by a repo invariant so it can
  never quietly become a derived/computed score. *(Default applied; the maintainer
  can choose to retire it from the API instead.)*


- **CI hygiene (audit PR D).** The CI workflow now declares least-privilege
  `permissions: contents: read`, **pins** `actions/checkout`/`actions/setup-python`
  to full commit SHAs (with version comments for Dependabot), adds a **blocking**
  correctness-lint lane (`ruff --select=F,B`, undefined-names + likely-bugs; the full
  style sweep stays advisory), and cancels superseded runs (`concurrency`). Enabling
  the blocking lane meant clearing the pre-existing F/B backlog: proper exception
  chaining (`raise … from …`), dead-import/dead-variable removal, and a couple of
  trivial bugbear fixes — all behavior-preserving (full suite green).


- **Safety & privacy hardening (audit PR C).** Closed a handful of edge gaps:
  the Wikipedia dump **edition code is now validated** before it can reach a
  filesystem path or fetch URL (a `../`/`/` in `wiki` is rejected with a clean 400 —
  path-traversal guard, at both the helpers and the four dump API endpoints); the
  **local LLM (Ollama)** now refuses to run while **airplane mode** is engaged and
  refuses a non-loopback `OO_OLLAMA_URL` (the local model never talks to a remote
  host); **CORS** was trimmed (dropped the dead `Authorization`/`Origin`/`User-Agent`
  allow-headers, shortened the preflight cache); DuckDuckGo discovery now passes its
  result URLs through the existing `http(s)` scheme allowlist; and the broken,
  recipient-capturing **`scripts/import_eml.py`** was removed (it referenced columns
  the live schema doesn't have and stored `To`/`Cc` addresses, against the
  anonymize-at-ingest rule).


- **Documentation accuracy pass (audit PR B, docs-only).** Brought the docs back in
  line with the code: the stale inline-handler figure (an old `onclick`-only count) is
  now the verified **295** (229 `onclick` + 35 `onchange` + 15 `onkeydown` + 14 `oninput` + 2 `onmouse*`)
  across CLAUDE.md and the audit log; the **ETHICS.md GPLv3 checklist** no longer
  overstates per-file headers (most modules carry an SPDX notice; the `LICENSE` file is
  authoritative — GPL needs no per-file header); the dead **`audit/scrape_log.csv`**
  runtime mandate was replaced with the real on-click diagnostics mechanism
  (`data/*_preflight.jsonl` + `field_test.jsonl` → the Settings debug bundle, never
  auto-transmitted); the README's "all 29 audit findings closed" now spells out that
  the `0.07` audit fixed 20 and deferred 9, all closed in `0.0.8` (`findings.csv` reads
  29/29 FIXED); and the **task-manager window** + **Wikipedia tracked-changes timeline
  tab** moved to "In progress / next" to match the RC gate's honest 🔶 (their shipped
  halves stay ✅).
- **Briefing caveats are now visible by default (ethics regression fix).** Each Home
  briefing card showed its **Caveat** only when you turned on a default-OFF "Show
  method & caveat" toggle — a regression against the permanent informed-consent rule
  that caveats are *visible by default, never hidden behind a calm-UI toggle*. The
  caveat now renders inline under every card's summary; the toggle (renamed **Show
  method**) gates only the verbose method/math. The caveat colour is now theme-aware
  so it clears **WCAG AA 4.5:1 on all 17 themes** (the old hardcoded amber failed
  contrast on the light themes); the corpus-tier and chain-of-custody warnings adopt
  the same colour. A new UI invariant (`#23`) locks the visibility in so it cannot
  regress again.

- **Collect, Sources, and Wikipedia moved into Settings (content-first).** The three
  acquisition/configuration tabs left the sidebar; their controls now live under
  **Settings → Collect** (scheduler, manual ingest, batch picker), **Settings →
  Sources** (managed-source list, candidates, add-source form), and **Settings →
  Wikipedia** (change-tracking, watch-a-page, and flagged-changes folded in beside
  the offline dumps that were already there). The sidebar is for *content* —
  acquisition/configuration belongs in Settings. Nothing is lost: the ⌘K palette,
  the on-page buttons, and any old `#ingest` / `#sources` / `#wiki` link all route
  into Settings automatically.

- **A leaner top bar.** The always-on CPU·RAM·↓ vitals strip moved off the top bar
  into the **task-manager window's System tab** (open it with the new task-manager
  button — vitals were already shown there); the raw API-reference (`/docs`) link
  left the bar too (still in the ⌘K palette and the Help tab). The bar is now just
  search · status · task-manager · help · language · airplane. A side benefit: the
  background poll no longer fetches vitals every 5 seconds — only when the
  task-manager window is open or a scrape is running.

- **The airplane (network) button moved to the top bar — icon-only.** It now lives
  in the top-bar status cluster instead of the sidebar foot, as a compact
  icon-only control (no text label): the airplane glyph's **fill** still encodes
  the state and hovering explains it. **Nothing about the safety changes** — the
  same one consent popup fires on every offline→online transition, and the
  onboarding coachmark follows the button to its new home. (UI-shell §3.)

- **New: an Analysis window over your search results (Group F, first slice).** A
  full-screen **Analysis** tab now opens from the Search tab's **Analyze →** button
  (and the sidebar): it shows the **keywords shared across the articles your search
  matched** — each keyword clickable into its own analysis window — and the
  **matched articles** themselves, under one subtab bar. A new article-set endpoint
  (`/api/insights/corpus-keywords`) aggregates keywords over the matched set
  (bounded to the top N by relevance, **disclosed**; counts only, never a score or
  verdict). A **When/Where/Who** subtab shows the people/organisations and places
  deduced across the matched articles (`/api/insights/corpus-www` →
  `corpus_who`/`corpus_where`; deduced from text, never confirmed). A **Links**
  subtab surfaces the outbound URLs **shared by two or more** of the matched
  articles (`/api/links/corpus`) — *shared-origin structure*, stated plainly:
  several articles citing the **same** link are one origin echoed, **not**
  independent confirmation. A **Sentiment** subtab shows the tone distribution of
  the matched articles from the stored per-article score — and **states plainly**
  that the tone method (VADER) is **English-lexicon based**, so it reports the
  English-scored share and warns that non-English scores are unreliable (closing a
  known disclosure gap). A **Sources** subtab shows how each source covers the
  matched set — article **volume**, mean tone, and the publication **span** — side
  by side, stated as *coverage, never credibility* (no ranking, no verdict). An
  **Advanced** tab lets you refine the analyzed set in place — search terms, source,
  language, and a date range — and re-runs every subtab at once (prefilled from your
  search; the groundwork for folding the Search tab in). The Mindmap subtab follows
  in a later slice. ×12 locales; guarded by
  `test_ui_invariants` #22. *(Later in 0.09: this window stopped being a single
  singleton — a search, keyword or Lead now **spawns its own named, closeable,
  persisted analysis tab** (a multi-document workspace), and both the sidebar
  **Analysis** tab and the separate **Search** tab were retired once the omnibar and
  the spawned windows had absorbed their tools.)*

- **Every outbound "source ↗" link opens the local preview first — everywhere.**
  Previously only Home-card evidence routed through the local link preview; search
  rows, the markets board, world-law, the agenda/events, and insights context still
  jumped straight out. They now all use one `extLink()` helper that opens the
  preview popup (what your corpus knows about the URL + a transparent outbound link
  whose text is the full address) before leaving the machine. No surface can
  regress to a bare jump (invariant #6e sweep; `test_ui_invariants`).

- **Windows: backups no longer fail with a file-in-use error.** Creating a backup
  (download, or an encrypted snapshot) made a temp `.db` via `mkstemp` but left its
  file descriptor open while unlinking the path — harmless on Linux/macOS, but
  Windows refuses to delete an open file (`WinError 32`). The three backup sites
  now close the descriptor **before** touching the path. (Also greens the Windows
  CI lane.) Plus CI portability fixes: the path-join test accounts for macOS
  `/private/tmp` and Windows `D:/tmp`, and the POSIX `install.sh` tests skip on
  native Windows (the runner only has a distro-less WSL `bash`).

- **The unlock screen now shows THE brand eye.** The passphrase/unlock screen drew
  a *different* eye (a double-arc + circle) from the rest of the app. It now uses
  the **one canonical brand mark** — the pointed-oval lid + #-grid iris, identical
  to the main UI and `assets/icon.svg`. One identity everywhere. Locked by
  `test_ui_invariants` #5 (now covers `unlock.html`).

- **Airplane-mode transition now shows which way you're crossing.** Toggling the
  network flashed a single red wash for *both* directions — conflating the two
  opposite meanings. Now the flash is **direction-aware**: going **offline** (the
  safe, grounded action) flashes a calm hue (never an alarming red); going
  **online** (the consented one) flashes the live accent. The consent popup and
  airplane semantics are unchanged. Guarded by `test_ui_invariants` #14c.

- **Insights indexes itself — the "Index corpus" button is gone.** Indexing
  already follows ingestion automatically (every new article is indexed as it's
  collected). Now any *legacy* backlog of not-yet-indexed articles is cleared by a
  **silent background top-up** the moment you open Insights — the visible
  "N to index" count simply ticks down to 0 on its own. No button, no manual
  reindex, no waiting-for-a-click; the existing "N/M articles indexed" pill is the
  honest freshness readout. (Removed the button + its command-palette action.)
  Guarded by `test_ui_invariants` #21.

- **The vitals bubble graduates to a Task-manager window.** The activity/vitals
  popover is now a wider, dedicated **tabbed window** (the same universal subtab
  component, its 5th surface) with **Tasks** and **System** tabs — the first slice
  of the long-requested task manager. The proven live job list (Stop/Pause/Cancel,
  dump-queue reorder) and the vitals readout are unchanged underneath; they're
  just organised under tabs in a real window instead of one long bubble. Title is
  now "Task manager". Next slices split Tasks → Active/Queue and add History +
  Sources/Schedule with per-job bandwidth/ETA controls. Guarded by
  `test_ui_invariants` #20. (×12: "Task manager", "Tasks".) *(Later in 0.09: those
  next slices shipped — Tasks split into **Active / Queue / Schedule**, downloads
  gained per-job **resume** and reorder across dumps and offline-map regions, and the
  standalone `/tasks` page was rebuilt into a Windows-Task-Manager-style window.)*

- **Home card families are now a lens, not a wall.** The briefing's card groups
  render a **vertical subtab bar** (the same universal `ooSubtabs` component, now
  on a 4th surface) with **"All cards" as the default** — a single prioritised
  feed — and one tab per family. Each family carries a **color hue**, shown as a
  dot on its tab and a **left accent on every card**, so the feed stays scannable
  even in "All". Cards are also **denser** (4+ fit per row). Completes the Home
  redesign (UI_SHELL_REDESIGN §5). Guarded by `test_ui_invariants` #19b. (×12: the
  one new string, "All cards".)

- **Home opens on its content: a compact stats strip on top, Quick actions gone.**
  The "At a glance" counts (articles · sources · keywords · …) are now a **slim,
  permanent strip pinned to the very top** of Home instead of a large panel pushed
  below the fold, and the **Quick actions** card grid is removed (everything it
  linked to is one click away in the sidebar). Home now leads with the at-a-glance
  strip then the Briefing — denser and content-first (UI_SHELL_REDESIGN §5; the
  card-families-as-subtabs slice follows). Guarded by `test_ui_invariants` #19.

- **One universal subtab grammar across the app.** Insights, Settings and the
  corpus/analysis window each had their own hand-rolled subtab code (different
  markup, different active-state tricks, inline `onclick`s). They now share **one
  reusable component** (`ooSubtabs`): a `<nav class="tabs">` of `data-tab` buttons
  that the component drives with proper **ARIA** (`role=tablist/tab`,
  `aria-selected`), **keyboard** navigation (←/→/↑/↓/Home/End with roving
  tabindex), and the existing hover-bubble + ×12 translation conventions — no
  inline handlers. Same look and behaviour everywhere, and the next surfaces
  (Home families, Markets categories) get it for free. Guarded by
  `test_ui_invariants` #18.

- **Home: the hero card is gone; the onboarding card now speaks 12 languages.**
  The full-width hero ("Understand the world as it really is." + the research-desk
  blurb + three nav buttons, with a time-of-day greeting) took space, served no
  purpose for an installed user, and was hardcoded English — it's **removed**
  (block + greeting JS + the dedicated `.hero` CSS), so Home opens straight on the
  Briefing. The **"Welcome — your corpus is empty" onboarding card** (heading,
  explanation, and "Seed sources" button) is now **keyed ×12 locales**, so it
  translates with the rest of the UI instead of staying English.

- **Commodity cards: the narrow-window data-point bug is fixed (honest sparsity).**
  A commodity card's mini-chart silently swapped in the **entire price history**
  whenever the selected window held fewer than two points — so the *smallest*
  time scale (e.g. "1 month" on a monthly series) paradoxically showed the **most**
  points (the full 5-year curve), while "1 year" showed ~12. The card now
  **respects the window**: `renderDashboard` no longer widens to full history, and
  `dashChartSvg` renders **honestly per invariant #16** — a connecting line only
  when the window is dense enough (`lineMin = 8`), otherwise **discrete dots** with
  the point count `n` and the early-corpus caveat ("dots shown, no curve
  interpolated through sparse points"); an empty window says so plainly. No more
  curve faked through a handful of points, and the smallest scale shows exactly
  the points that fall inside it. (No new strings — the caveat keys already ship ×12.)

- **Airplane-mode onboarding coachmark — teach the one online/offline switch.**
  The app boots offline (airplane mode) by design, which left first-time users
  with no hint how to start. A dismissible bubble (`#net-coach`) now anchors to
  the airplane button and invites *"You're offline. Switch off airplane mode to
  go online and start collecting,"* with a **Go online** and a **Not now**. It is
  the **invitation layer only**: "Go online" routes through the normal
  `toggleNetwork()` → **the ONE consent popup still fires** (`ensureOnline`); the
  coach never flips the network itself (guarded by `test_ui_invariants` #14b). It
  is **prominent on the first two launches, subtle after, capped, and retired for
  good** once you go online or tap "Not now" (remembered locally — never naggy).
  It anchors to the button by position, so it follows the button when the
  top-bar move lands. Ships **×12 locales** (3 new strings; "Go online" reused).

- **Restore is now ADDITIVE-ONLY — the destructive replace path is gone.** A
  journalist's corpus is evidence; a restore must never overwrite it (maintainer
  ruling 2026-06-13). The two destructive "replace the live database" restore
  paths — `POST /api/database/restore` and `POST /api/safety/restore/encrypted`,
  both via `restore_from_bytes` (which did an `os.replace` of the live file) —
  have been **removed entirely** (not merely demoted), along with the functions
  behind them (`restore_from_bytes`, `restore_encrypted_backup`). The **merge
  engine is now the ONLY restore** (`/api/backup/v2/restore/{preview,commit}`):
  it complements the corpus duplicate-lessly, keeps your local version on a
  conflict, and can refuse — but never replaces. The legacy "Restore
  (destructive)" buttons and their "replaces the current corpus" wording are
  retired from Settings (backup *creation* — the raw `.db` and encrypted
  snapshot downloads — stays). A new guard test
  (`tests/test_additive_restore_only.py`) fails the build if any replace-restore
  endpoint or function ever reappears, so the guarantee can't silently regress.
  The torture suite (SIGKILL-mid-merge, atomic swap, crown no-silent-decrypt) is
  unchanged and green — the merge restore it covers is untouched.

- **Downloaded Wikipedia dumps can feed the corpus (the living-source path).**
  Until now a downloaded multistream dump could be *read* one page at a time but
  never *entered the corpus*. `ingest_dump_pages(wiki, titles)` (and the
  `POST /api/wiki/dumps/corpus-ingest` endpoint) now read a **bounded,
  operator-chosen list of titles** from the local dump (offline — no network) and
  upsert each as a corpus article through the **same `index_article` hook** the
  watched-page sync uses (keywords + When×Where×Who follow). Articles are keyed
  on the canonical wiki URL, so a page ingested from a dump and later refreshed by
  the live tracker update the **same row** — no duplicate; per-edition source
  (`Wikipedia (xx)`, `xx.wikipedia.org`) keeps them filterable. The shared upsert
  is factored out of the watched-page sync (`upsert_wiki_corpus_article`), so both
  paths are identical by construction. The list is bounded on purpose — a full
  edition is millions of pages, so whole-dump streaming stays a later slice; honest
  per-title reasons (`no-multistream-dump`, `title-not-in-index`) come straight from
  the reader. `tests/test_dump_corpus.py` builds a tiny, format-faithful dump and
  proves create / idempotent-unchanged / honest-skip.

- **The Back button navigates tabs instead of escaping to the passphrase
  screen.** Tab switching used `history.replaceState`, so it left no history
  entries; and a locked API response did `location.href = "/unlock"`. The only
  prior entry was therefore `/unlock`, so the browser Back button landed the user
  on the passphrase screen. Now each user tab-switch **pushes** a history entry
  (a `popstate` handler re-renders the tab on Back/Forward; the initial load
  still *replaces*, so the first tab isn't a dead Back), and every hop to/from
  `/unlock` uses `location.replace` — the locked redirect and the post-unlock
  return both replace — so the unlock screen never sits in the back stack.
  `tests/test_back_button_nav.py` pins the contract.

- **Corpus-wide WHO: people & organisations across the whole corpus.** The
  When/Where/Who substrate (T12) persists the deduced people and organisations
  per article; a new aggregation now rolls them up to the **whole corpus** —
  `GET /api/insights/who` (and `queries.who_aggregate`) returns the most-seen
  names with **honest counts only**: distinct-article **spread** and summed
  in-text **mentions**, ordered by spread. Filterable by class
  (`person` | `organization`), by window (`days`), and by `country`; `min_articles`
  hides one-offs; `coverage_articles` states the denominator (how many articles
  carry any who-extraction at all). There is **no score** — names are lexical
  surface forms the extractor does **not** disambiguate (same-name people merge;
  a name is not a confirmed identity), so every figure ships with a `method`
  string and the standing caveat *"Deduced from text, never confirmed."* This is
  the ruled corpus-wide WHO aggregation remainder of When/Where/Who.
  `tests/test_who_aggregate.py` proves the counts, ordering, class/window/country
  filters, the `min_articles` HAVING, and the honesty (no score, method+caveat).

- **Windows portability: explicit UTF-8 on every text file read/write.** Eight
  text reads/writes relied on the platform default encoding — harmless on
  Linux/macOS (UTF-8) but a hard crash on Windows (cp1252) with
  `UnicodeDecodeError: 'charmap' codec can't decode byte …` the moment a file
  holds a non-ASCII byte. The primary culprit was the **seed-catalog loader**
  (`yaml.safe_load(path.read_text())` over `configs/sources.yml`, which carries
  accented source names) — plus the law catalog, the coverage targets, the
  settings/sources YAML, an exported sources file, and serving `index.html`.
  All now pass `encoding="utf-8"`, covering **both** the builtin `open()` and
  pathlib's `Path.read_text()`/`write_text()`. This is a **real runtime bug**
  for Windows users, not just a test-lane artifact — surfaced by the Windows
  portability observation lane. A new **static ratchet**
  (`tests/test_utf8_file_io.py`) scans `src/` and fails the build if any text
  read/write (builtin `open` **or** `read_text`/`write_text`) ever ships without
  an explicit encoding again — necessary because the bug is invisible on the
  Linux CI that gates merges (Linux already defaults to UTF-8). Binary opens and
  computed-mode opens are exempt by construction.

- **Corpus-wide WHERE: places across the whole corpus.** The When/Where/Who
  substrate (T12) persists the places deduced per article; a new aggregation
  rolls them up to the **whole corpus** — `GET /api/insights/where` (and
  `queries.where_aggregate`) returns the most-mentioned places with **honest
  counts only**: distinct-article **spread** and summed in-text **mentions**,
  ordered by spread, each carrying the gazetteer **lat/lon** when known (`null`
  otherwise — no fabricated position; `placed` counts the mappable rows).
  Filterable by `kind` (`city` | `country`), by window (`days`), and by the
  place's own `country`; `min_articles` hides one-offs; `coverage_articles`
  states the denominator. There is **no score**, and every figure ships with a
  `method` string and the caveat *"Deduced from text, never confirmed."* — the
  sibling of the corpus-wide WHO aggregation. `tests/test_where_aggregate.py`
  proves the counts, ordering, coordinates, the kind/window/country filters, the
  `min_articles` HAVING, and the honesty.

- **Parallel collection: fetch many hosts at once, politely; write serially.**
  The collect pass can now fetch **different hosts concurrently** via a bounded
  worker pool (`collect_parallelism`, default **1 = sequential, unchanged**;
  raise it to opt in). This is the remaining half of the Tor speedup (parallel
  *dumps* shipped earlier): N concurrent fetches over Tor = N circuits = aggregate
  throughput multiplies — and it composes with per-host stream isolation so each
  concurrent host is on its **own circuit**. The binding guardrail holds by
  construction: the `EthicalFetcher` now takes a **per-host lock** around the
  robots check + rate-limit + GET + body read, so **one host is hit by at most
  one request at a time** (politeness is never traded for speed) while different
  hosts run in parallel. Writes stay safe — each worker uses its **own** DB
  session and writes **serialise through the single-writer gate**, so "parallel
  fetch, serial write" is achieved without a separate writer thread; aggregation
  runs on the consuming thread (no shared-counter races). Kept **opt-in (default
  1)** until field-validated; the task manager will tune it. Exposed in the
  scheduler config API. `tests/test_parallel_collect.py` proves same-host
  serialisation (the politeness guarantee), different-host concurrency, that the
  pool covers every source, and the setting round-trip.

- **Per-host Tor stream isolation: each source rides its own circuit.** Over a
  SOCKS (Tor) proxy, the `EthicalFetcher` now gives **each host its own Tor
  circuit** — a per-host SOCKS username triggers Tor's `IsolateSOCKSAuth`, the
  same primitive the parallel dump downloads use (#110), now applied to ordinary
  collection. This is the safe answer to "protect the user from other sources":
  no exit node or circuit observer can link the user's activity **across**
  different sources, and it needs **no clearnet exposure** (it's Tor Browser's
  "isolate by first-party domain" model). A host's page fetch **and** its
  `robots.txt` share that host's circuit, so the isolation is complete (robots
  is never leaked onto a shared base circuit). It's automatic and on by default
  when a SOCKS proxy is configured (`OO_TOR_STREAM_ISOLATION=0` disables it), and
  a **no-op** for an HTTP proxy or no proxy — the isolation is computed once from
  the *original* host so every redirect hop stays on the one circuit. No new
  anonymity is claimed; this only compartmentalises what the user's proxy already
  provides. The complementary clearnet-for-Tor-hostile-sources hybrid stays an
  explicit, consented, per-source choice (never automatic) — see
  `FUTURE_DEVELOPMENTS.md` → "Reliable Tor & per-source transport".
  `tests/test_tor_stream_isolation.py` proves per-host circuits, distinct
  circuits per host, the robots+page sharing, and the disabled/non-SOCKS no-ops.

- **The single-writer gate: writers serialise, so two never collide on the
  SQLite lock (keystone #1).** The store is single-writer by design, but two
  *writers* still race at the SQLite layer, and a long collection pass could
  hold the writer past `busy_timeout` — the loser then raised "database is
  locked" and historically discarded fetched data (the field-log copper/nickel
  loss; `run_write_with_retry` was the surgical band-aid). The proper fix is now
  in place: a process-wide, reentrant write gate (`src/database/writer.py`)
  through which every write queues *in Python* — only one thread is ever inside
  a write transaction, so SQLite never sees two concurrent writers and the
  timeout never fires. It is wired automatically via SQLAlchemy session events
  (acquire on a session's first `flush`, release on `commit`/`rollback`), so the
  ORM write paths — ingest, markets, wiki, law, the API write endpoints — need
  **no call-site change**; the handful of raw-SQL writes that bypass the ORM
  (VACUUM) take the gate explicitly. The gate is reentrant (a thread can hold it
  across nested sessions), observable (honest `grants`/`contended`/wait-time
  counters that will feed the task-manager System view), SQLite-only (a server
  PostgreSQL backend keeps its own MVCC), and disableable via `OO_WRITE_GATE=0`
  as a field escape hatch. Readers are untouched — a read-only transaction never
  takes the gate, so WAL concurrency is preserved. This supersedes the retry as
  the primary mechanism (the retry stays as defense-in-depth) and is the
  prerequisite for safe **parallel collection** (parallel fetch, serial write).
  New `tests/test_write_gate.py` proves the contract and that six threads
  writing a real file-backed store concurrently never lock and are serialised.

- **Collection efficiency & honesty from the field log (RSS conditional GET +
  discovery commerce filter).** Two fixes from the 2026-06-13 field analysis:
  - **RSS conditional GET (finding F).** At 1-minute collection intervals ~93%
    of feed items were duplicates — the feeds had not changed, yet each was
    re-downloaded and re-parsed every pass. The fetcher now sends
    `If-None-Match` / `If-Modified-Since` (from per-feed validators) and treats
    **`304 Not Modified` as a valid result** (empty body, not a `FetchError`);
    `ingest_source` stores the `ETag`/`Last-Modified` per feed in a new
    `feed_fetch_state` table and **skips parsing entirely on a 304**. The table
    is separate from `sources` on purpose — `create_all` materialises a missing
    *table* on every existing database at boot, so there is no ADD COLUMN
    migration to run and no "no such column" risk in the collection hot path
    (validators are opaque HTTP tokens, stored and echoed verbatim, never
    parsed). Backward compatible: a plain fetch sends no conditional headers and
    behaves exactly as before. (Per-feed *backoff* for feeds that never send an
    ETag is deferred to the continuous-collection batch, where the scheduling
    lives.)
  - **Discovery no longer suggests storefronts (finding D).** Citation discovery
    had surfaced `shop.popsci.com`, `store.popsci.com` and
    `popularscienceprints.com` — merch, not journalism. A conservative,
    explainable filter (`is_commerce_domain`) drops candidates with a leftmost
    `shop.`/`store.`/`buy.` label, a `.shop`/`.store` commercial gTLD, or a
    `…prints` name. Discovery candidates are never auto-enabled, so the only
    cost of a rare false positive is one un-suggested domain.

- **Continuous collection + airplane-mode boot + per-country fair ordering
  (content-first, the field-test "scraping stopped" fix).** Three linked changes
  realise the maintainer's ruling that *"scraping should never stop"* and the app
  should *"boot offline, then collect continuously once the operator says go"*:
  - **The app now boots in AIRPLANE MODE (offline) every time** — startup engages
    the offline state explicitly, so nothing scrapes until the operator crosses
    online once (the one consent, `POST /api/scheduler/start`). Zero-network boot
    was already a non-negotiable; it is now *explicit and visible* in the airplane
    toggle. The old "autostart at boot" is retired by this ruling (boot is always
    offline). Gated by `OO_NO_SCHEDULER`, so tests/headless setups are untouched.
  - **When online, collection is CONTINUOUS.** The scheduler no longer runs one
    pass and then idles `interval_minutes` (which is exactly why a field tester
    saw scraping "stop" — it was idling, not crashing). With `continuous=true`
    (the new default) passes run back-to-back with only a short, interruptible
    gap, so while online the corpus fills permanently. `continuous=false` restores
    the old run-once-then-wait cadence.
  - **Per-country round-robin ordering** (`round_robin_interleave`) reorders each
    pass so every country gets a turn before any country gets a second — one
    source per country, then repeat. This breaks the US-volume bias *structurally*
    (equal turns per country, not turns proportional to how many sources a country
    has). Within-country order is preserved; sources without a country share one
    bucket; nothing is ever dropped. The activity/plan preview reflects this order
    honestly. (Parallel fetch, the onboarding country/language picker, and demoting
    the cross-kind arbitration modal to a silent queue are the next Group-B slices.)

- **Parallel, circuit-isolated dump downloads (the Tor speed fix for dumps).**
  Dump downloads ran strictly one at a time (`max_concurrent = 1`), so over Tor
  a single slow circuit was the ceiling — 56K-modem speeds. Now up to
  `max_concurrent` dumps download **in parallel** (default 3, env-tunable via
  `OO_DUMP_CONCURRENCY`); dumps write files, not the DB, so there's no
  single-writer contention. Crucially, each download carries a **per-stream
  SOCKS token** (its URL), so Tor's `IsolateSOCKSAuth` gives each its own
  circuit instead of sharing one — aggregate throughput actually multiplies.
  The T9 reorderable queue is **preserved**: when more dumps are requested than
  the capacity, the excess queues and stays prioritisable (fr-before-en still
  works). Slot accounting is race-safe (a slot is claimed under the lock before
  launch), and a stale `downloading` status from a killed process is demoted to
  `paused` (resumable) on reload. Bounded + conservative because dumps share one
  host — per-host politeness is never traded for speed.

- **No per-run source cap — collection covers EVERY source.** The scheduler
  capped each pass at `max_sources_per_run` (clamped 1–1000), which silently
  *selected* which sources to skip — a selection that can't be justified
  (maintainer 2026-06-13). The cap now defaults to **0 = unbounded**: rss/crawl
  passes, market rules, and watched wiki/law items all cover everything, every
  pass; a positive value is still honoured as an explicit soft cap. The
  "Max sources / run" control is removed from the UI. (Ordering still decides
  what runs *first* — the bandwidth priority ladder — but nothing is excluded.)
  Implemented via a shared `capped()` guard (`src/database/query.py`) because
  SQLite `LIMIT 0` returns nothing, the opposite of "no limit".

- **One guarded socket factory: the kill switch and proxy now cover every
  fetch path (closes a transport leak).** Four paths — Wikipedia dump
  downloads, the MediaWiki API client, ORES scoring, and the gated DuckDuckGo
  discovery — built their own bare `requests` sessions, so **airplane mode did
  not stop them** and, worse, the in-app proxy was **not applied**: a user who
  set Tor only in the app (not the OS) would have had multi-GB dump downloads
  egress over **clearnet** — a silent transport downgrade the project forbids.
  They now all route through `src.safety.fetcher.guarded_session`, a
  `requests.Session` subclass that checks the global kill switch on **every**
  verb (so it cannot be forgotten) and applies the protected-mode proxy. The
  stale hardcoded `OpenOmniscienceBot/0.4` User-Agent is replaced by the honest
  version from pyproject (Wikimedia's API mandates a descriptive bot UA, kept
  even over Tor; the DuckDuckGo HTML endpoint keeps its browser UA). The
  socket-importer ratchet allowlist shrinks **6 → 3** (only the EthicalFetcher,
  loopback Ollama, and the factory itself may import an HTTP client now).
  New `tests/test_guarded_session.py` pins the three guarantees and proves all
  four consumers are wired through the factory.

- **No fetched data is lost to a transient database lock.** A field session
  (2026-06-13) caught commodity prices that were **fetched successfully over
  Tor and then discarded** — copper, aluminum, nickel, zinc all stored with
  `OperationalError: database is locked` because the import's commit lost the
  single-writer race against a long-running collection pass (which can hold the
  writer past the 30 s `busy_timeout`), and the import gave up on the first
  error. The write is now wrapped in `run_write_with_retry`
  (`src/database/write.py`): on a transient lock it rolls back and re-runs the
  idempotent unit of work with exponential backoff + jitter, so the points
  persist instead of vanishing. Non-lock errors still surface immediately;
  this is the safety net ahead of the single-writer queue that will remove the
  contention entirely.

- **CI made deterministically green again (pinned tools + real fixes).** Two
  unpinned linters had drifted and were reddening **every** PR with no code
  change, each masking the next:
  - **mypy** (unpinned floor) reported one extra error (129 > 128). Pinned to
    `mypy==2.1.0`; baseline lowered to **127** after fixing the two genuine
    latent bugs the type errors flagged — the HTTP 429 handler read
    `exc.retry_after`, absent on slowapi's `RateLimitExceeded` (the handler
    meant to degrade gracefully would itself raise `AttributeError`), and an
    article metadata row called `html.escape()` on a possibly-`None` region.
  - **bandit** (unpinned) then failed on `B314`: `src/wiki/dumpread.py` parsed
    Wikipedia dump XML with the stdlib parser, vulnerable to entity-expansion /
    XXE attacks. Fixed for real — the dump (untrusted network input) is now
    parsed with **`defusedxml`** (a genuine defense, not a suppressed warning),
    and bandit is pinned (`bandit==1.9.4`).

- **Installer: the passphrase moment, fixed live.** The one-line
  `curl | bash` install crashed at "Initialising the database" on a fresh
  machine — encryption-by-default means a new store NEEDS the user's
  passphrase choice, which a blind non-interactive init cannot make. The
  installer now: tries env-driven init first (existing stores,
  `OO_DB_PLAINTEXT`/`OO_DB_PASSPHRASE`); otherwise **asks on a real
  terminal** (reading `/dev/tty`, so it works under `curl | bash`):
  encrypted with confirm-twice, the honest no-recovery warning and length
  guidance, or plaintext behind a typed `PLAINTEXT` confirmation with the
  risk stated, or defer; with no terminal it **defers honestly to the
  in-app first-launch prompt** — starter sources seed themselves at the
  first unlocked boot, so nothing is lost. Never a traceback, never a
  silent default.

- **V0.1 alpha preparation: the reflective plans (docs).** Two
  maintainer-commissioned analyses landed: **user-centric reflections**
  (FUTURE_DEVELOPMENTS — six personas, six contradictions faced honestly,
  deduced features A1–A9 with the Claim Workspace as flagship: a guided
  evidence-trail pipeline answering "is this true?" without ever issuing a
  verdict) and the **transversal audit 07**
  (`docs/audit/07_TRANSVERSAL_AUDIT_V01.md` — tool-by-tool science/truth/
  disclosure table, tamperability incl. source-side cloaking, long-use
  performance unknowns, ranked missing sources, neutrality as
  representation-vs-declared-baselines, ten named aggregator biases and
  which updates can fix, steps B0–B7). Plus the recorded superseding
  Wikipedia ruling: edition-wide automatic tracking after a dump download
  (per-article tracking to be retired) — design + filed questions, not yet
  implemented, per instruction.

- **Wikipedia pages become first-class corpus articles (the living-source
  bridge, maintainer-ruled 2026-06-12).** Watched pages now enter THE corpus:
  one article per page (canonical wiki URL) under a per-edition "Wikipedia
  (xx)" source, carrying the **newest version** of the text — the tracker
  refreshes `latest_text` (+ the revid it corresponds to) whenever edits
  land, and the corpus row re-indexes idempotently through the one
  `index_article` hook, so **general full-text search, the keyword
  aggregator and When×Where×Who all follow the latest version
  automatically**. Wikitext is reduced to plain text by a bounded, stated
  lexical strip. `POST /api/wiki/corpus/sync` backfills existing watchlists
  locally (zero network). Migration `b6c7d8e9f0a1`. Honest gap recorded as
  now-blocking for the full version engine: stored revision diffs are
  truncated summaries, not reconstructable patches — the per-revision
  storage decision (full text vs patches+checkpoints) is elevated in
  FUTURE_DEVELOPMENTS, and the dedicated tracked-changes tab is the named
  next slice.

- **Local-first link previews on Home cards (T16 slice 1 — invariant #6
  extended, first target).** External evidence links on Home cards no longer
  jump straight out: they open a **local preview** first — what your database
  already knows about the URL (known source, a stored local copy with the
  reader link, how many of your own articles cite it with examples, tracked
  law/Wikipedia matches, the local copy's top keywords) — built from local
  reads only and saying so. The outbound anchor's **visible text is the full
  URL**, and clicking it still passes the external-link confirmation popup
  (layered consent). Enforced in the invariants suite (#6e). +12 chrome
  strings ×12 locales.

- **Offline dump reader (T14 slice 1) + the ruled dump-list limit.** New
  Wikipedia dump downloads default to the **multistream** form and its tiny
  companion index rides along automatically — that pair is what makes a
  downloaded dump *readable*: Settings → Wikipedia gains **"Read a page from
  a downloaded dump"**, which scans the index for the title, decompresses one
  small block at its byte offset, and shows the page's raw wikitext entirely
  on this machine (zero network; scan stats shown; a case-insensitive match
  is offered and labelled; legacy single-stream files are honestly reported
  as non-seekable with a re-download hint). The dump-download language list
  is now **limited to the app's languages** (the 12 UI locales + the
  stoplist-evidenced corpus languages) per the maintainer ruling — the
  watched-pages edition picker keeps the full curated list. +17 chrome
  strings ×12 locales; 9 new tests against a format-faithful synthetic
  multistream dump built in-test.

- **The omnibar (T13 slice 1).** The Ctrl/⌘-K command palette now federates
  over the corpus itself: `/api/search/omni` serves the first three hits per
  group — articles (FTS5, relevance-ordered), keywords (indexed prefix),
  sources, watched Wikipedia pages, tracked law documents — **with the true
  totals disclosed in each group header** (the display bound never hides the
  magnitude). Index-backed only, never scan-on-type; a half-typed Boolean
  ("drought AND") falls back to a phrase match instead of erroring
  mid-keystroke. Article hits open the LOCAL reader first; keyword hits open
  their corpus window; "Run the full Boolean search" hands off to the Search
  tab prefilled — nothing the Search tab does is lost. A discreet Boolean
  reminder sits at the palette's foot (hover carries the long form). +8
  chrome strings ×12.

- **Weather corroboration cards — "if this, then SUGGEST user to fetch"
  (maintainer-asked 2026-06-12).** When ≥3 collected articles mention the same
  climate-event word (curated 12-language seed vocabulary,
  `configs/corroboration_rules.yml`, provenance in-file) together with the same
  deduced place inside one time window, a Home card in the *investigate* bucket
  OFFERS an independent check — it is computed locally and states "this card
  made no network call". The fetch is one bounded (place, window) Open-Meteo
  ERA5 reanalysis slice (`POST /api/weather/context`), triggered only from the
  card's button behind the one consent popup, through the single ethical fetch
  path (kill switch, robots fail-closed, protected-mode proxy inherited);
  results render one chart per variable (mixed units on one axis would be a
  fabricated comparison) with CC BY 4.0 attribution, the
  reanalysis-not-station-truth note and the disk cache disclosed; transport
  failures return the honest verdict taxonomy. +7 chrome strings ×12 locales.
  Slice 1 of the Open-Meteo layer (see FUTURE_DEVELOPMENTS). Alongside it, the
  **Open Commons Mirror sister project** (server-scale open-data preservation,
  the "reliable memory" pillar — tamper-evident by hashes and transparency
  logs, tamper-resistant by independent replication) is recorded as a designed
  concept with the maintainer's intent and open questions.

- **Performance batch (maintainer field report 2026-06-12: 6.4k articles /
  228k keywords / 243 MB corpus got "very slow"; the keyword export failed).**
  Measured on a synthetic corpus of exactly that shape (`scripts/perf_harness.py`,
  deterministic, in-process, zero network), fixed, re-measured — same machine,
  comparative numbers: **keyword diagnostics export 14.1 s → 4.0 s** (encrypted
  profile 33.8 s → 7.8 s) and **streamed** (bounded memory, immediate first
  byte; envelope byte-compatible, contract-tested); **Home briefing recompute
  36.6 s → 1.5 s** (the MinHash inner loop was 95% of it: exact numpy
  vectorisation with a parity-tested pure fallback + a memo across the three
  producers that cluster the same window, audit finding F-005); insights map
  ~550 ms → ~215 ms (tuple aggregation instead of ORM entities). Mechanics
  shipped: a covering index on `keyword_mentions` (model + migration
  `e2f3a4b5c6d7` + boot self-heal for installs that never run alembic);
  per-language cap applied BEFORE the work (semantics unchanged); statement
  deadlines on the heavy read path (typed 503 — "aborted after N s" — never a
  hung UI; `OO_STATEMENT_TIMEOUT_S`, default 60); `PRAGMA optimize` + bounded
  first-boot ANALYZE at startup; `mmap_size` for PLAINTEXT stores only (never
  through the SQLCipher codec — that speed-up cannot exist, so it is not
  claimed); Library/coverage counts cached 30 s with `computed_at`/`cache_ttl_s`
  disclosed in the response; and a **Settings → Database maintenance** tool
  (VACUUM + optimize) reporting real freed bytes, with "reclaimable space" from
  `PRAGMA freelist_count` (+8 chrome strings ×12 locales).

- **Agenda astronomy layer (T11 slice 1).** Full and new moons computed
  **locally** with the standard Meeus algorithm (ch. 49, periodic + planetary
  corrections) — zero network, zero data files — and **verified against gold
  references in the test suite**: the book's own worked example (49.a, the
  February 1977 new moon) to within ~26 seconds, and the published 2024
  almanac full-moon dates. `/api/events/astronomy?year=` serves the phases
  with `method` and `accuracy` fields (ΔT non-application stated, never
  hidden); the agenda month grid shows moon glyphs whose hover bubble carries
  the method — informed consent down to the moon. +2 chrome strings ×12.

- **When×Where×Who persists at ingest (T12, the convergence substrate).**
  The date/place/entity extractors — reader-only until now — persist their
  deduced candidates **at indexing time** through the one `index_article`
  hook, so live ingest, re-index and backfill all anchor them: new
  `article_mentioned_places` and `article_entities` tables (people and
  organizations separate by design), every row carrying **snippet provenance
  and the rule note** that decided it, idempotent per article, and a
  deduction failure never blocks keyword indexing (tested). Deduced stays
  labelled deduced — never promoted to fact.

- **Seasons + the climate record (T11 slice 2).** Equinoxes and solstices
  computed locally (Meeus ch. 27, verified against the book's example 27.a
  to ~9 s and the published 2024 dates) with **hemisphere-honest naming** —
  "June solstice", never "summer solstice": seasons are opposite across
  hemispheres and undefined at the equator, and the payload says so. The
  bundled **El Niño episode dataset** (`/api/events/climate`) follows the
  NOAA CPC ONI convention with per-file provenance and an explicit
  **verification-pending flag** — drafted entries are never presented as
  verified before the clearnet check. IPCC-as-a-source with
  prediction-tracking ("were their anticipations right after all?") and
  agenda↔Wikipedia linking recorded as designed concepts with filed
  questions.

- **Markets/indices: transport-aware honesty (the 2026-06-12 Tor diagnosis).**
  Feed failures now carry a **verdict taxonomy over the real error**:
  *refused* (connection refused/reset — over Tor commonly one exit's refusal;
  the live log imported 21/28 FRED series while others failed in the same
  run) ≠ *robots-disallowed* (the host's choice, honored, never retried or
  evaded) ≠ *dead-series* (HTTP 404/410 — the catalog entry needs a verified
  replacement; retrying cannot help) ≠ *unreachable* ≠ *offline* (kill switch
  engaged). Transient verdicts get ONE bounded feed-level retry on top of the
  fetcher's own backoff; policy verdicts never. The Indices/Markets boards
  list each failure with its verdict and honest note, and a **Retry failed
  feeds** button re-runs exactly the honestly-retryable keys
  (`import-all?keys=`). The dead World-Bank-monthly FRED ids
  (PGOLDUSDM/PSILVUSDM/PSAWMUSDM) now surface as *dead-series* instead of
  undifferentiated failures — replacements await clearnet verification (this
  build environment cannot reach FRED to verify; honesty over speed).
  USER_MANUAL gains the "Running over Tor" chapter. +5 chrome strings ×12.

- **Settings: backup v2 becomes the UI's primary path (the OS-grade mandate's
  last user-facing mile).** Data & backup now leads with the signed archive:
  one passphrase-encrypted file carrying everything (plaintext only as a
  deliberate, explained choice that excludes signing keys), and **Restore =
  merge with a preview**: upload → dry-run plan table per data domain (new /
  already present / conflicts-kept-local, with conflict samples), the
  verification verdict up front, Apply disabled when verification fails (the
  engine would refuse anyway — the UI does not invite it), one-shot commit
  token, safety snapshot stated, import history visible. The legacy
  replace-style tools are demoted into a collapsed "older tools" block —
  available, never silently lost. ~36 chrome strings ×12 locales; UI contract
  pinned by tests. *(Later in 0.09: this single encrypted file hit the AES-GCM
  ~2 GiB ceiling on large corpora, so the **volumes + parity** large backup was
  added for those (see the entry at the top); and the demoted replace-restore
  "older tools" were **removed entirely** — restore is now additive-only.)*

- **Network switch → airplane mode + online consent (field report #2 item 1).**
  The sidebar toggle is now ONE constant airplane glyph whose **fill is the
  state** (filled = offline engaged) — action glyphs no longer label state.
  **Every offline→online transition passes a single consent popup**: it names
  the action ("Start a collection pass…", "Fetch market and index data…",
  "Download a Wikipedia dump"…) and lists the machine's **local interface
  addresses** read from the kernel's tables (`/api/system/interfaces`,
  psutil) — never a public-IP echo before consent, because that would itself
  be a network call; the popup says honestly that the public address is
  whatever the ISP/VPN presents, unchecked. Scheduler responses now carry the
  network state, so the toggle repaints **immediately** on implicit
  transitions (collect-start clears the kill switch) instead of waiting for
  the 5 s poll. Kill-switch reliability gains a build-failing **socket-importer
  ratchet**: exactly six modules may import an HTTP client (the guarded fetch
  path, loopback Ollama, the gated discovery channel, three wiki fetchers);
  any new direct importer fails the suite until consciously routed through the
  fetch path. UI invariant #14 enforces all of it; +15 chrome strings ×12
  locales.

- **Keyword policy: the three systemic findings from field report #4.**
  (1) **Source self-names are suppressed at extraction** as a per-article
  rule, never a stoplist: a keyword equal to the article's OWN outlet name
  ("The Moscow Times" ×213 in the live export) or domain label is byline/
  footer boilerplate and is skipped — while the same term mentioned by OTHER
  sources stays a real keyword, so coverage *about* an outlet is untouched.
  Re-indexing applies it retroactively (indexing replaces an article's
  mentions). (2) The diagnostics export gains **per_source_concentration**:
  keywords whose articles sit ≥90% in one source while covering ≥25% of that
  source's articles (both sides ≥10) are listed as boilerplate/navigation
  suspects — the Swedish "alla artiklar" ×118 shape — with real counts and
  stated thresholds, strongest first, capped at 200; flagged, never
  auto-hidden. (3) Every exported keyword carries **language_mismatch**:
  true when the stored language disagrees with the signature's dominant
  article language (the de-tagged-English attribution noise) — evidence for
  the operator, never a silent correction.

- **A permanent language switcher in the top bar.** All 12 locales in one
  menu — conventional flag as a visual cue only, the **native name** is the
  identifier (flags ≠ languages); one click re-translates the entire UI
  through the one exact-match engine, keeps the Settings selector in sync,
  and persists locally. Constant top-bar footprint; RTL-aware menu placement.
  UI invariant #15 enforces it.

- **The one chart toolkit (`ooChart`), slice 1.** Interactive charts as
  ruled: cursor-anchored **wheel zoom through time**, **drag-pan**,
  hover/click → exact **pinned X/Y readout**, double-click reset, legend
  chips that toggle series — with the detailed-curves rules built into the
  component: the **full-resolution series always renders** within the visible
  window (never downsampled), and **sparse series render as honest points**
  (n shown, early-corpus caveat, a line only when ≥8 points support it — no
  curve interpolated through 3 dots). Labelled discrete gridlines via the
  shared formatter; ISO week/month buckets parsed natively. Wired first onto
  the markets symbol chart and the Insights keyword trend; UI invariant #16
  enforces the rules. +4 chrome strings ×12.

- **The universal "hover for information" convention.** One consistent,
  theme-aware affordance across the whole UI: anything carrying layered
  information shows a **dotted accent underline** (text) or a **tiny accent
  corner dot** (buttons, pills, icons), and opens one shared styled bubble on
  hover, **keyboard focus, or touch long-press** — capabilities the native
  tooltip never had. Marking is automatic (driven by the translated `title`
  mechanism + a MutationObserver), so new surfaces inherit it and it cannot
  be forgotten; the bubble re-reads the live translated text, so all 12
  languages work by construction. One delegated listener and pure CSS —
  no per-element handlers, no animation loops. UI invariant #17 enforces it.

- **Task manager + download arbitration, slice 1 (the twice-repeated ask).**
  Every network task is now a **visible job**: `/api/jobs` aggregates live
  from the owning systems — the collection pass, every Wikipedia dump with
  its real queue position, the fetch currently on the wire (domain only) —
  deliberately keeping no shadow state, so the view cannot disagree with
  reality. The dump downloader becomes a **true queue** (one download at a
  time; later requests genuinely queue, persisted across restarts) with
  **operator reordering** — the "fr before en" case works end-to-end (↑↓
  buttons + API, tested). The activity-chip popover is now **Tasks &
  collection**: jobs with progress bars and Stop/Pause/Cancel (stopping
  collection states its kill-switch side effect — informed consent), the
  detailed collection panel, hardware vitals as the compact bottom row. New
  heavy starts **ask** when another network task runs (who is busy, proceed
  or wait) — never a silent pile-up. +18 chrome strings ×12.

- **The corpora system, slice 1 — the Links substrate + the window.** A
  keyword now opens as a **corpus window** (⊞ Corpus next to the resolved
  term): Trend (the interactive toolkit), member Articles, and **Links** —
  the anti-false-triangulation view: which member articles **share outbound
  links**, with per-URL independence notes ("a shared origin means agreement
  is ONE path, not independent confirmation") and distinct-source counts.
  `/api/links/shared` serves counts and structure only, never a credibility
  verdict; the method travels in the response. +12 chrome strings ×12.

- **De-US-centring the source catalog (the cycle's KEY POINT, first batch).**
  Three real defects fixed at the root: (1) `Source.country` had a silent
  `default="US"` — every source created without an explicit country was labelled
  American (the live-test "US = 1,553" inflation; the canonicalised catalog's real
  US share is ~14%). The default is gone; unknown is now honestly NULL. (2) Mixed
  country encodings ("US" / "us" / "united-states") across five tables. (3) The
  keyword-mention indexer truncated legacy values into *wrong* codes
  ("china"→`ch`=Switzerland, "germany"→`ge`=Georgia), corrupting the temporal
  map's geography. **One conversion layer** (`src/catalog/countries.py`: all 249
  ISO 3166-1 codes + names + aliases + continents, iso-codes-derived, dependency-
  free) now canonicalises every write path (seed, CSV import, metadata, mention
  indexing) to lowercase ISO-2 and renders **full country names** everywhere
  user-facing. Migration `a3b4c5d6e7f8` canonicalises existing databases,
  re-derives default-suspect US values from the catalog/ccTLD (else NULL — the
  value was never asserted), and rebuilds mention geography from the corrected
  sources. The shipped catalogs (1,750 entries) are rewritten canonical, with a
  regression test rejecting any drift. The Library tab's World coverage panel
  gains **Regional balance** — per-continent sources + countries-covered against
  the working floors in `configs/catalog_targets.yml` (labelled aspirations,
  drafted from the real catalog shape) and a top-country **concentration guard**;
  `scripts/catalog_coverage_report.py` prints the same acceptance metric offline.
  Sources/coverage APIs return `country_name`/regions and accept full-name
  filters; the tab anchor is now `#library` (legacy `#database` links redirect);
  the coverage panel polls live (Refresh button retired). +14 chrome strings ×12
  locales.

## 0.08 part 2 — the sense-making horizon

Part 2 of the `0.08` cycle (the whole roadmap push ships under `0.08` per maintainer
direction; plan: [`docs/archive/releases/RELEASE_0.0.8_PLAN_PART2.md`](archive/releases/RELEASE_0.0.8_PLAN_PART2.md),
WP1–WP5 all delivered):

- **Methods appendix** (*Search → Methods appendix*): one click turns the current search
  into a Markdown document carrying the app version, the **verbatim** query, and a
  provenance row per article (source · date · URL · content SHA-256) — optionally with the
  signed evidence bundle in the same response, so a fact-checker hands over document +
  proof together. Records selection only; asserts no conclusion (and says so).
- **Versioned export contract** (`oo-export-1`): JSON exports are self-describing envelopes
  (schema, app version, generated-at, the exact generating query, count); CSV columns stay
  byte-identical with the same provenance as `X-OO-*` headers. Plus a **citation-graph
  export** (`/api/links/export.graphml` / `.json`): the who-cites-whom graph, counts only,
  the no-inferred-credibility caveat embedded in the file; opens in Gephi/yEd/NetworkX.
- **Scheduler accountability**: every run — success *and* failure — appends one auditable
  line to `scheduler_runs.jsonl` (served by `/api/scheduler/runs`); an **opt-in drop-folder
  export** writes each run's new-articles delta as envelope JSON into a local folder a
  newsroom pipeline can watch (empty = off, the default).
- **Corpus synthesis** (*Search → Synthesize results*): one local-model call across ≤ 20
  articles — shared facts, disagreements, open questions, with numbered citations back to
  the members; stored per member with model + prompt-version provenance; "assistance,
  never a verdict" travels with the output.
- **Offline source discovery** (RM-19, first increment): the app stages source
  *candidates* from two network-free channels — domains your articles repeatedly cite, and
  packaged-catalog outlets for thinly-covered countries. Transparent by construction:
  every candidate carries its evidence, runs are budgeted (`discovery_per_run`) and logged,
  a Home card announces what awaits review, and **promotion still creates a disabled
  source you must enable**. The DuckDuckGo channel deliberately does not exist yet — it
  ships only behind the external-lookup gate once this staging UX has proven itself.
- New table `source_candidates` (migration `a9b8c7d6e5f4`); +33 tests across the part.

## 0.08 — executing the product roadmap: trust gates + investigation recipes

The `0.08` cycle executed the post-audit product roadmap
([`docs/archive/releases/RELEASE_0.0.8_PLAN.md`](archive/releases/RELEASE_0.0.8_PLAN.md), WP1–WP9 all
delivered) and closed **every remaining audit finding — the register reads 29/29 FIXED**.

- **Investigation recipes (the headline).** The Home briefing gains three space-time
  scenario cards, computed entirely from your own corpus (producers never touch the
  network): **Promises due** (an article mentioned a date that was *in the future* when
  published — it has now arrived), **Edit-war burst** (a tracked Wikipedia page editing at
  ≥3× its own prior weekly rate), and **Region gone quiet** (a usually-covered country
  stopped arriving — honestly caveated as a fact about *your corpus*, not the region).
  Each card carries an **"Open investigation ↗"** button that opens a dedicated dashboard
  (`/investigate`) **in a new browser tab** — related panels auto-assembled from existing
  APIs, the card's caveat verbatim at the top, and a "Go deeper" strip where every
  suggestion is a manual action with its parameters shown. Fully URL-parameterised:
  shareable, re-openable, several investigations in parallel while the main UI stays free.
  The card schema guard extends to recipes: score/verdict-shaped parameters are
  mechanically rejected. Per-recipe switches live in **Settings → General**.
- **The one external call is now opt-in.** *Discover by topic* (the only feature that
  contacts a third-party service — it sends your topic query to DuckDuckGo) is **disabled
  by default** and refuses with an honest message until enabled in **Settings → Safety →
  External topic discovery** ("Your query leaves this machine"); `OO_DISCOVERY_EXTERNAL=1`
  for headless use. RSS discovery of your own sources stays local-path and ungated.
- **Weekly security cadence.** CI runs bandit + pip-audit every Monday on a schedule, so a
  freshly published CVE surfaces without waiting for a push.
- **`Mapped[]` ORM migration.** All 296 columns across the 26 models moved to SQLAlchemy
  2.0 typed mappings with **zero schema drift, proven** (byte-identical before/after schema
  dumps, committed as evidence). mypy fell 303 → 128 errors, and CI gained a **type-check
  ratchet**: the error count can never rise again.
- **Test depth.** +42 tests: the politeness-delay arithmetic (fake clock), endpoint
  coverage for the last untested routers (reporting — including evidence-bundle **tamper
  detection** — LLM HTTP layer, framing, keyword management), the discovery gate, the
  recipes, and a new repo invariant: **no `print()` in library code** (CLI surfaces
  allowlisted), enforced forever.
- Suites at cycle close: **858 passed / 6 skipped** (full) and **754 / 6** (core-only).

## 0.07 — full audit cycle (hardening, truth-up, performance)

A six-phase, evidence-driven audit of the whole repository (baseline → architecture →
quality → stabilize → optimize → docs; reports in [`docs/audit/`](audit/), findings in
[`docs/archive/audits/findings.csv`](archive/audits/findings.csv)). 29 findings: 20 fixed, 9 deferred with
rationale. Highlights:

- **Ethics invariant restored (ETH-01, the audit's one real invariant breach):** RSS-feed
  *discovery* used to fetch pages with raw `requests`, bypassing robots.txt, the SSRF
  guard, and per-host rate limiting. It now goes through the same `EthicalFetcher` as all
  ingestion, with regression tests proving robots-fail-closed and SSRF refusals apply.
  The one remaining external call — *Discover by topic* querying DuckDuckGo — is now
  explicitly documented as a user-triggered, opt-in exception (`docs/SECURITY.md`).
- **Safe-by-default config:** `.env.example` rewritten to the real `OO_*` surface
  (previously advertised `0.0.0.0` binds, a wildcard Ollama CORS, an auto-download that
  doesn't exist, and JWT/auth secrets for an auth system that doesn't exist); Config
  defaults now loopback; the app version is single-sourced from package metadata
  (was reported three ways: 0.02 / 0.03 / 0.0.7).
- **Performance (measured, `scripts/benchmark_audit.py`):** dropped a B-tree index over
  the full article body that no query used — **a 50k-article DB shrinks 354 → 130 MB
  (−63%)** (migration `f1a2b3c4d5e6`; run `make migrate` on existing databases).
  Recency-browse verified at p50 1.3 ms on 50k rows; near-duplicate clustering verified
  linear (no O(n²)).
- **Reliability:** the fetcher now retries *transient* failures (network errors, 429,
  5xx) with bounded backoff — never 4xx or robots/SSRF refusals — staying rate-limit
  polite. New regression tests for the body-size cap, redirect cap, and DNS-rebinding
  refusal.
- **A core-only install is now green:** analysis-dependent tests skip (instead of
  failing) when the `[analysis]` extra is absent.
- **Dead code quarantined:** six packages (~4,400 LOC: `ingestor`, `scraper`,
  `custom_types`, `compliance`, `audit`, `reports`) moved to `quarantine/dead_src/`;
  `bandit -r src/` now reports zero issues.
- **CI:** runs on every pushed branch (the old trigger was pinned to `0.04` and silently
  skipped pushes to the default branch); adds a core-only-install job, plus bandit and
  pip-audit gates.
- **Docs truth-up:** `docs/ARCHITECTURE.md`'s fossil "NOT FUNCTIONAL / conceptual only"
  database section replaced with the verified reality (SQLite supported and tested;
  PostgreSQL honestly labelled untested scaffolding with no search); doc sprawl
  consolidated (`NEXT_VERSION` merged into `ROADMAP`, presentation archived, ~68 MB of
  legacy audit dumps pruned from the tree — retrievable from git history).
- Lint/format: `ruff --fix` + `ruff format` across the tree (887 → 312 advisory
  remainder); style debt no longer obscures diffs.

## 0.07 — space & time, and a calmer GUI

The `0.07` cycle threads the separate verticals (news · insights · law · markets) onto a
shared **space-time** spine and tidies the interface. *(This entry covers the space-time /
GUI slice; other `0.07` work — events agenda, hazards relay, keyword super-groups,
personality, i18n — ships in sibling pull requests.)* Nothing weakens the local-first,
no-server, no-telemetry posture; every new surface states its limits.

- **Temporal map (new tab).** Every locatable, datable signal on one zoomable
  equirectangular world map under a **time slider** from antiquity to the near future:
  curated historical/scheduled **anchors** (`configs/world_timeline.yml`), your **geocoded
  corpus** (publication date), **dates mentioned in article text** (extracted), and opt-in
  live **hazards**. Density strip + play, per-kind legend, semantic-zoom labels, persisted
  layer/window prefs, click-for-detail with a **"Find coverage in your corpus"** cross-link
  and a **"Near in space & time"** panel (co-occurrence, *never* cause). **Honest by
  construction:** a pin needs *both* a coordinate and a date (no coordinate → no pin);
  country-level pins flagged approximate; scholarly date doubt carried in the note.
  Offline **coastlines** via `scripts/build_world_outline.py` (public-domain Natural Earth;
  lat/lon graticule fallback — never fabricated). `GET /api/timemap` (+ `/range`).
- **Article date-tags.** A high-precision extractor (`src/timemap/dateextract.py` — explicit
  dates only; no bare years or relative phrases) turns the dates a story is *about* into
  **per-article tags** in a dedicated table (`article_mentioned_dates`), each a **candidate
  with its provenance snippet**, **confirmable/rejectable** in the offline article reader and
  **filterable** across the corpus (`GET /api/article-dates/by-date`). `/api/article-dates/...`.
- **Customize → Settings.** The floating "Customize" drawer becomes a first-class
  **Settings → Appearance** section; Settings is reorganized into **Appearance · General ·
  Wikipedia · Data & backup · Safety**. Both standalone Customize buttons removed to free the
  chrome; the sidebar footer gains a **Settings** shortcut.
- **Discoverability.** A Home **"See it in space & time"** scenario card and an Insights-map →
  Temporal-map link.

## 0.06 — Phase B: safety, sense-making, accessibility & governance

A second slice of the `0.06` work, organised around four themes from
the "Next version — action plans" section of [`ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md). Each ships an honest Phase 1 today; none weakens the
local-first, no-server, no-telemetry posture. See [`GOVERNANCE.md`](GOVERNANCE.md).

- **At-risk-user safety (`src/safety/`).** New **Settings → Safety** panel and `/api/safety`
  routes: a passphrase **encrypted backup/restore** (AES-256-GCM + scrypt — reuses the
  audited crypto primitives; a wrong passphrase or tampered file fails *loudly*, never
  silently); a **panic wipe** that overwrites-then-deletes the corpus, keys and caches
  (honest about the SSD/copy-on-write limit — only full-disk encryption guarantees a true
  wipe); and a **Protected fetch mode** that sends a generic User-Agent through a proxy you
  run (e.g. Tor), labelled with its honest limit — *we cannot guarantee anonymity*. Also a
  `panic` CLI and an `--ephemeral` run mode (RAM-only data dir, wiped on exit).
- **Story lineage — "trace to the primal source" (`src/signals/lineage.py`).** For a
  near-duplicate cluster echoed across many outlets, reconstruct the **primary → first
  report → echoes** chain by publication time, detect **wire attribution** ("according to
  Reuters", "(AFP)"), and surface the structure so original reporting is foregrounded over
  derivative echoes. Honest bright line: *"earliest we saw" ≠ "the truth"* — it shows
  structure; the human judges. New Home producers **Story lineage** and **Coverage advisor**
  (surfaces geographic/linguistic skew in *your* collection — a suggestion, never a filter).
- **Accessibility & i18n.** A keyboard **skip-to-content** link, ARIA landmarks/labels on
  navigation and icon-only buttons, a polite **live region** for toasts, `aria-current` on
  the active tab, and a keyboard-operable command palette. New chrome strings translated to
  the complete locales (de/es/fr now 100%); `scripts/i18n_report.py` measures locale
  coverage and can gate CI.
- **Governance & acceptable use ([`GOVERNANCE.md`](GOVERNANCE.md)).** A statement of purpose
  and explicit **dual-use red lines** (no individual tracking, no biometric ID, no
  private-channel ingestion, no automated verdicts, no central server, no silent filtering —
  *absent by construction, not configurable*), enforced by a **red-lines tripwire test** in
  `tests/test_repo_invariants.py`.

## 0.06 — the intelligence layer (Phase A: the Home briefing)

The first slice of the `0.06` "intelligence layer" — the **GUI spine**. The unifying
idea is *one measurement engine, many domains*; this ships the engine's framework and
its first pure primitive, and turns **Home into a triage briefing**. Guiding docs:
[`ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md) (what & why) and
[`ROADMAP.md`](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md) (how); user guide: [`USER_MANUAL.md`](USER_MANUAL.md).

- **`src/signals/` — pure, DB-free measurement primitives.** First shipped:
  `concentration` (Gini coefficient + top-N share), property-tested with exact
  hand-computed values and honest *undefined → None* behaviour (no fabricated zeros).
  The *same maths* intended for media-ownership and people-prominence concentration.
- **`src/briefing/` — the card + briefing framework.** A `Card` is one measured signal
  + evidence + method + caveat, sorted into an editorial bucket. A **producer registry**
  makes every feature `corpus → [Card]`, so new capabilities appear in the *same* feed.
  Producers **degrade loudly** (return nothing + log) when inputs/optional deps are
  absent — never a fabricated card.
- **Home is now the briefing:** cards grouped by bucket (*rising · overtold · undertold
  · investigate · check-the-framing · watch · context · data-integrity*), with triage
  (dismiss/restore, reversible) and a **method & caveat** transparency toggle. Built on
  the existing tested shell — same element IDs, no functional regression.
- **"Now"-status producers (no new math, real numbers):** Rising (trending),
  Framing-split (per-source VADER tone of a trending term), Record-reshaped (Wikipedia
  flagging), Price↔narrative (honest scipy correlation), Stale-data (market-rule
  freshness), and **Diet self-audit** (the new `concentration` primitive over *your*
  sources).
- **Card → draft → newsletter:** pin cards into a draft accumulator (+ your notes) and
  **export Markdown** in which every claim carries its source links, method and caveat —
  reproducible journalism. Custody receipts referenced via Evidence & custody.
- **Performance:** precompute → cache → serve cached. The briefing never computes per
  request; the scheduler refreshes it after each scrape (`briefing_cache.json`).
  Dismissals/draft are small local JSON files — single-user, local-first, never sent.
- **Honesty guard *in code*:** `assert_no_score_fields()` rejects any `Card` field that
  implies a composite trust/quality score (the §6 ban) — enforced at import and by a
  test. Numeric values live in `signal` as a single measured quantity with a method,
  never a blended score.
- **API:** `/api/briefing` (cached feed), `/refresh`, `/dismiss`·`/restore`, and the
  `/draft` accumulator with `GET /draft/export.md`. New in-app doc `USER_MANUAL.md`.
- **Tests:** `test_signals_concentration.py`, `test_briefing.py`, `test_briefing_api.py`
  — full suite green; no regressions.

### Phases B–E — the signal substrate, source integrity, annotations, verticals

- **`src/signals/` complete (Phase B):** the pure, DB-free measurement substrate —
  `near_dup` (MinHash + LSH near-duplicate clustering), `coordination` (an actor graph
  from near-dup co-publication + lockstep timing + shared host), and `novelty`
  (information contributed vs an incremental corpus index). Property-tested on crafted
  fixtures (a syndicated story collapses; an independent original stays separate; a pure
  echo scores ~0 novelty).
- **Source integrity & anti-amplification (Phase C, `src/integrity/`):** the §6 keystone.
  A per-source **profile of measured dimensions with NO composite score** (enforced by a
  test); **user-guided actor-collapse** — the app *proposes* collapsing a coordinated
  flood with its evidence, the user *disposes* (per-cluster or global), every applied
  collapse stays flagged + expandable, reverting reproduces the raw equal counts exactly,
  and **no collapse is applied without an explicit action**. The 40-puppet-flood
  acceptance is a passing test. New cards: **echo-chamber**, **lonely-signal**,
  **capacity-implausible**. New **Source integrity** GUI tab. See `USER_MANUAL.md`.
- **Crowdsourced signed annotation bundles (Phase D, `src/annotations/`):** publish
  source annotations (ownership/leaning/coordination/corrections) as a **hybrid-signed,
  portable bundle** (reusing the custody signer); import the bundles you trust (opt-in
  **web of trust**); **transparent aggregation** shows *who asserted what* and surfaces
  dissent, never averaging it into a score. A tampered bundle is refused. See
  `USER_MANUAL.md`.
- **World-law change-tracking vertical (§5, `src/law/`):** a **worldwide catalog of real
  official primary sources** (national legislation databases, official gazettes, IP
  offices, open case-law/filing systems — `configs/legal_sources.yml`) seeded **by
  default**, ingestible/searchable through the same ethical pipeline. A curated set of
  consolidated-law documents is tracked for change (baseline → normalised-text diff →
  honest large-change flag, reusing the Wikipedia engine), exposed via `/api/law/*`, a new
  **World law** GUI tab, and a `law` scheduler mode. New cards: **law-change** (watch) and
  **model-legislation** (cross-jurisdiction near-dup). New `LawDocument`/`LawRevision`
  tables via Alembic migration. A research mirror, never legal advice — every record links
  to its official gazette. See `USER_MANUAL.md`.
- **Phase E (composable cards):** **emotion-category** measurement around a keyword
  (`src/awareness/emotion.py`, lexicon-based, ships a minimal English sample, overridable
  via `OO_EMOTION_LEXICON`, degrades loudly); **IP/legal news cards** (IP-litigation
  pulse + ownership-change deal-language).
- **Novelty-weighting (§6 D, opt-in):** `story_prominence(weight_by_novelty=True)` and
  `/api/integrity/prominence?weight_by_novelty=true` additionally down-weight
  low-information echoes — off by default (anti-amplification stays user-guided, never
  silent), the equal view reproduced exactly when off.
- **Honesty guards everywhere in code:** no composite trust score on a Card, a Source
  profile, or an annotation kind; anti-amplification is never silent; aggregation never
  averages dissent.
- **i18n:** new chrome strings added to the maintained locales (en/de/es/fr); the
  English-fallback design keeps every other locale working.
- **Tests:** `test_signals_near_dup.py`, `test_integrity.py` (incl. novelty-weighting),
  `test_annotations.py`, `test_awareness_emotion.py`, `test_law.py` (+ A's tests). Full
  suite green.

## 0.05 — full interface redesign (now the default branch)

A ground-up redesign of everything the user sees, built on top of the existing,
tested data layer (same endpoints, same element IDs — no functional regression).
Reasoned from the personas outward in [`docs/DESIGN.md`](DESIGN.md).

- **New shell:** a collapsible **sidebar grouped by intention** (Investigate ·
  Collect · Trust · System) replaces the flat tab strip; a slim top bar carries
  live status and the command-palette trigger.
- **Renamed for humans:** *Ingest → Collect*, *Database → Library*, *Chain of
  custody → Evidence & custody*; **Markets** is marked advanced and can be hidden.
- **New Home dashboard:** orientation for non-technical users — at-a-glance counts,
  scheduler state, and big quick-action cards.
- **In-app Help/docs reader:** renders the User Manual (and other guides) inside the
  app, offline, with find-on-page — backed by a new read-only, allow-listed
  `/api/docs` endpoint.
- **Command palette (Ctrl/⌘-K):** jump to any tool, run common actions, or open any
  doc, all by typing.
- **Live customization drawer:** 8 themes, accent swatches, density, text size,
  sidebar collapse, and per-tool visibility — stored locally only, never transmitted.
- **Refined visual system:** token-based theming, depth, motion, accessible focus
  rings, responsive/off-canvas layout — still 100% dependency-free (no CDN, no web
  fonts, no framework), so it runs fully offline.

### Toward 50,000 sources — honestly

- **Political-spectrum catalog (`configs/sources_spectrum.yml`):** ~280 new, real,
  well-known outlets across ~95 countries / ~30 languages, hand-tagged by **leaning**
  (lean-left … lean-right) and **ownership** (public-broadcaster / state-media /
  wire-agency) with topic keywords — the editorial dimension Wikidata can't provide.
  Merged at seed time (de-duped by domain); leanings are reputational, contestable
  and easy to override.
- **Generator tuned for scale:** `configs/catalog_query.yml` now targets ~50k+ —
  ~249 countries × broader media types at `limit: 5000`. The honest path to tens of
  thousands of *real, attributable* sources is running the Wikidata generator (and
  `--merge-csv` for GDELT/Media Cloud), **not** fabricating dead RSS URLs. See
  `docs/ROADMAP.md`.

### A contradictory take + a second interface to compare

- **`docs/DESIGN.md`** argues the *opposite* case — that a polished,
  customizable "console" may be the wrong fit for a sovereign, offline,
  trust-first tool — and proposes an antithesis.
- **"Desk" (`/desk`, `src/static/desk.html`):** a calm, editorial, content-first
  alternative interface. No persistent sidebar (navigation is on-demand via a
  job-framed home + a ⌘K jump overlay), two opinionated themes (Ink/Paper), serif
  typography, a reading-width column, and a persistent "nothing leaves this
  machine" trust line. It shares the *exact* engine and content panels with the
  default ("Console") interface, so the comparison isolates the philosophy.
- **Two installer icons:** `install.sh` now creates **Console** and **Desk**
  launchers (distinct icons); `scripts/launch.sh` takes a `console|desk` argument
  and detects an already-running server, so both can run side by side on the same
  data. New read-only `/desk` route serves the alternative.

### Coverage honesty, branch hygiene & docs alignment

- **`docs/ROADMAP.md` — a coverage ledger.** Names every blind spot and labels it
  *voluntary* (deliberate) or *involuntary* (to be measured). **Images and all
  visual/binary media are now an explicit, documented exclusion** (owner's choice:
  storage on one affordable machine, and honest image analysis isn't feasible at
  scale) — already enforced by the crawler's `_SKIP_SUFFIXES`. Also records the
  social-media exclusion, paywall/robots policy, and the planned register-
  triangulation + capture–recapture method for *sizing* the unknown.
- **No work lost across branches.** `0.05` (branched from `claude/kind-lovelace-ulpTc`)
  already contained the chain-of-custody feature; the only artifact unique to `0.04`
  was `docs/PRESENTATION_PUBLIC.md`, now cherry-picked onto `0.05`.
- **User Manual aligned to the 0.05 interface:** sidebar groups, the command palette
  (⌘K), Customize, the Home dashboard, the in-app Help/docs reader, the two
  interfaces (Console `/` and Desk `/desk`), and the renamed tools (Ingest→Collect,
  Database→Library, Chain of custody→Evidence & custody).

### Multilingual UI, link co-citation, and measurable coverage

- **Multilingual UI wired (i18n Phase 2):** `i18n.js` is now included in both Console
  and Desk, with a **Language** picker (12 languages) in Settings. Dynamically-
  rendered chrome is translated automatically via a debounced `MutationObserver`;
  English fallback for untranslated strings; RTL via `<html dir>`. (Behaviour still
  wants a browser pass.) Complete reference translations ship for en/fr/es/de; the
  rest are selectable English-fallback stubs.
- **Article link detection wired (link analysis P0/P1):** ingest now populates
  `article_links` with outbound **external** links (best-effort, fail-open;
  internal/image/ad/social/tracker excluded; `OO_NO_INDEX=1` disables). New
  read-only `/api/links` endpoints — `stats`, `top-cited` (url|domain, windowed),
  `articles-by-link` — answer "which articles cite the same source." Counts only,
  no scoring (the old fabricated link analyzer stays quarantined).
- **Coverage made measurable:** honest **ccTLD inference** (`src/catalog/cctld.py`)
  backfills missing `country`/`language` at seed time (generic/ambiguous ccTLDs stay
  unknown), lifting country-tagged coverage ~19% → ~33%; and **source provenance** is
  recorded as a `via:<origin>` tag — first steps of the `ROADMAP.md` measurement plan.

## Unreleased — UI polish, live data, and a full user manual

A wave of usability work on top of the feature set below, plus documentation:

- **Live, animated data:** the active tab refreshes itself on an interval while on
  screen — live article/database counts, scheduler state, Insights indexing
  progress, and Wikipedia tracking — with smooth count-up tweens for headline
  numbers.
- **Sources / Database split:** the old combined tab became two — **Sources**
  (add + a filterable, sortable, paginated management table with inline
  enable/priority/delete and CSV import/export) and **Database** (live honest
  stats + clickable World-coverage view).
- **Scheduler-first Ingest tab:** automatic ingestion (start/stop/scrape-now, RSS /
  crawl / markets / Wikipedia modes, language/type/tag targeting with a **Preview
  targets** action) is the primary surface; manual feed/URL ingest sits below.
  Empty-DB onboarding banner with a one-click first run.
- **Markets dashboard:** analysis-first cards with adjustable time scales and
  out-of-the-box curated data; the feed/rule configuration is tucked into a
  collapsible "most users won't need this" section.
- **Offline article view** + framing surfaced in Insights.
- **Insights keyword filtering:** stronger multilingual stopword removal plus a
  user-editable exclusion list (Settings → Keyword filtering, and ✕ in Insights).
- **Wikipedia language picker moved to Settings**, **grouped by continent**
  (Europe/Asia/Africa/…, largest editions first within each), expanded to ~147
  editions across all continents (plus a "Constructed" bucket), with a
  **type-to-filter** search box; it also accepts any free-text edition code.
  `src/wiki/languages.py` gained a `region` field + `languages_by_region()`, and
  `/api/wiki/languages` now returns both a flat list and a continent-grouped
  `groups` form.
- **Docs:** added an extensive end-user manual ([USER_MANUAL.md](USER_MANUAL.md))
  covering every tab, control, setting, workflow, env var and API area, and an
  [ROADMAP.md](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md) capturing in-flight design decisions
  (notably a planned chain-of-custody "automatic, background, dummy-proof"
  redesign — not yet built).

## Unreleased — tabbed UI, markets, worldwide coverage, insights, wiki

A large feature wave (all tested; dependency-free vanilla-JS UI; no fabricated data):

- **Tabbed UI + management:** Sources & Database (live stats, source management,
  world coverage), Settings (theme + SQLite **backup/restore**), in-app
  **scheduler** (start/stop, rss/crawl/markets modes) and a **bounded recursive
  crawler** (same-domain discovery, robots fail-closed, depth/page caps).
- **Markets:** per-source **price-extraction rules** (numbers only from a verified
  CSS selector — `Test` action), **official CSV price feeds** (FRED→World Bank/EIA)
  + custom-URL import, charts and honest price↔news correlation, and a packaged
  worldwide markets catalog. See [USER_MANUAL.md](USER_MANUAL.md).
- **Worldwide source catalog:** a **data-derived generator** (Wikidata CC0 +
  optional GDELT/Media Cloud) for news + institutions per country, coverage report,
  and **CSV import/export** of the source list. See [ROADMAP.md](archive/roadmaps/DESIGN_MEMORY_pre-0.2.md).
- **Insights — keyword & entity analytics:** extraction at ingest (people/orgs/
  places as single units; opt-in spaCy), a mention store with context, and
  trends / PMI associations / per-country-city map. See [USER_MANUAL.md](USER_MANUAL.md).
- **Wikipedia change-tracking (foundation):** per-language editions, delta storage
  (diffs not re-copies), and honest large-edit/revisionism flagging (incl. ORES).
  See [USER_MANUAL.md](USER_MANUAL.md).

New migrations: `b7c1d2e3f4a5` (market rules), `c3d4e5f6a7b8` (keyword mentions),
`d4e5f6a7b8c9` (wiki tracking).

## Unreleased — honest chain of custody (Phase 5)

The deferred "signed chain-of-custody reporting" pillar, built honestly and made
operator-configurable:

- **Custody core (`src/custody/`):** an append-only, hash-chained, **signed** log
  of actions on an item; **hybrid Ed25519 + post-quantum ML-DSA** signatures with
  AND semantics and honest labels (never a silent downgrade); "existed no later
  than T" timestamping via a self-asserted local clock or Bitcoin-anchored
  **OpenTimestamps**; pluggable anchoring (offline `local` default, OpenTimestamps,
  and public-chain providers that refuse honestly rather than faking receipts).
  Offline verification via `scripts/verify_custody.py`.
- **GUI-configurable settings (`src/custody/settings.py`):** post-quantum signing,
  anchoring mode, and auto-log-on-ingest are now runtime-editable from a **Chain of
  custody** web-UI panel and `GET/PUT /api/custody/settings`, persisted to
  `custody_settings.json`. The API/UI always report the **effective** state
  (preference *and* library availability), so PQC/OpenTimestamps can never appear
  enabled when the supporting extra is absent. Auto-log defaults to the legacy
  `OO_CUSTODY_ON_INGEST` flag until a preference is saved.
- Documented in [USER_MANUAL.md](USER_MANUAL.md); endpoints added to
  [ARCHITECTURE.md](ARCHITECTURE.md).

## 0.4 — Trustworthy core + honesty pass

A near-total rebuild around a small, genuinely-working spine, plus a ruthless
audit/debug pass. Highlights:

**Core (Phases 0–1):** single `pyproject.toml` on Python 3.13; clean DB session
layer (no import-time side effects, WAL); one ethical fetch path (robots.txt
fail-closed, rate-limited) → trafilatura extraction → dedup + provenance; real
SQLite **FTS5 Boolean search** (AND/OR/NOT, phrases, precedence); CSV/JSON export;
dependency-free offline web UI; Qubes-aware installer; honest docs.

**Capabilities (Phases 2–5):** local LLM via Ollama (HTTP, loud 503 degradation);
commodity prices + **real scipy correlation** (no fabricated p-values); real
source-uptime monitoring + z-score anomalies; IMAP email into the unified corpus;
honest EXIF metadata verification; **Merkle + Ed25519 signed evidence bundles**
with a standalone verifier.

**Phase 6 — repository honesty:** purged ~19k lines of fabricated/dead code (live
ratio 36%→68%); removed the hallucinated LLM model catalog; auto-seed the full
~1,780-source catalog on first run; Alembic migration path with a CI drift gate;
salvaged Pillar-2's genuine statistics into `src/analysis` and **quarantined the
remaining pillars** (intent preserved — see PILLAR_INTENT_MAP).

**Full re-audit (2026-06):** quarantined the fabricated `link_analyzer` stack;
fixed broken endpoints and salvaged-stat bugs (chi-square crash, regression CI,
odds-ratio); closed the evidence-verification trust hole (pinned key + full-item
Merkle + domain separation); fixed email charset corruption, ingest rollback
isolation, the core-only-install boot, and the whole P2 backlog (DI to
`Depends(get_db)`, shared rate limiter, bounded uploads, cache/url/regex/compression
fixes). See [HISTORY.md](HISTORY.md). 400+ tests, all green.

## 0.01–0.03 (historical)

Early concept releases (forked from HTTrack). Largely non-functional / design-only;
superseded by the 0.4 rebuild. Retained only in git history.
