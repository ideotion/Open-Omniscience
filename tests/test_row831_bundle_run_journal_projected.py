"""Row 831: the Diagnostics zip carries the run journals through the Field data projection, never raw.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``run-journal.json`` carried the journals' lines verbatim: a backup's label (``run_begin`` and ``runs[].label``), the folder it
was written to, an error's message and traceback, and the free-text reason of the discard line (#2628). The zip is the file the
user may share, and it is also the maintainer's main diagnosis tool, so the texts diagnosis leans on (an error's message and
traceback, a reason, a beat's SQL label) are kept through an ALLOW-list (``src.monitoring.vocab_mask``: numbers, the app's own
words and thread names; everything else is ``<x>``) rather than dropped. These tests plant private values in real journals,
including inside an error's message and traceback, build the archive through its own writer with the members that read the
journals, and scan the bytes of EVERY member for them, while the diagnosis is still there (the coordinator's reproduction with
the real writers is the last test: a gate holder, a step label and the SQL come through unchanged).
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from src.api.diagnostics import bundle
from src.api.diagnostics.field_import import (
    run_journal_lines_projected,
    run_journal_traceback_reduced,
)
from src.backup import runlog
from src.monitoring.vocab_mask import masked

LABEL = "smith-family-photos-2026"
FOLDER = "/home/jsmith/Backups/smith-family-photos-2026"
ERROR_PATH = "/media/jsmith/EXT-HDD/oo-staging/part-0007.db"
FAKE_PASS = "correct-horse-battery-staple-7731"
#: A beat's statement label is the merge's own SQL text (``merge._stmt_label``; a path is a bound parameter, never in the text).
SQL_LABEL = "INSERT INTO main.articles SELECT * FROM inc.articles WHERE id > ?"
PLANTED = (LABEL, FOLDER, ERROR_PATH, FAKE_PASS, "jsmith", "EXT-HDD", "part-0007", "Backups")
MESSAGE = f"[Errno 28] No space left on device: '{ERROR_PATH}' while writing {LABEL} to {FOLDER} passphrase={FAKE_PASS}"
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/home/jsmith/oo/src/backup/merge.py", line 2931, in _copy_table\n'
    f"    con.execute(sql)  # {LABEL}\n"
    '  File "/home/jsmith/.venv/lib/python3.13/site-packages/sqlcipher3/dbapi2.py", line 88, in execute\n'
    "    raise\n"
    f'  File "{FOLDER}/hook.py", line 3, in run_{LABEL.replace("-", "_")}\n'
    f"OSError: {MESSAGE}"
)


@pytest.fixture()
def journals(tmp_path, monkeypatch):
    monkeypatch.setattr(runlog, "run_logs_dir", lambda: tmp_path / "run_logs")
    monkeypatch.setenv("OO_RUN_JOURNAL", "1")
    monkeypatch.setattr(runlog, "_BEAT_INTERVAL_S", 3600.0)
    runlog._CURRENT = None
    yield tmp_path / "run_logs"
    cur = runlog._CURRENT
    if cur is not None:
        cur.end("test-teardown")
    runlog._CURRENT = None


def _planted_runs(d) -> tuple[str, str]:
    """Two journals written by the real writer: a discarded import and an import that failed, each carrying the planted values
    where the app puts such things; and a hand-written beat file with the shape of a stall."""
    rl = runlog.begin("import", label=LABEL, dest=FOLDER, source_name=LABEL)
    assert rl is not None
    first = rl.run_id
    with runlog.stage("prepare_staged"):
        pass
    runlog.milestone("knobs", workers=4, mode="auto", spill="scratch", profile=LABEL, folder=FOLDER, cache_mb=512.5)
    runlog.end("ok")
    assert runlog.mark_discarded(
        first, why="group-discarded", reason=f"refused while restoring {LABEL} from {FOLDER} (passphrase: {FAKE_PASS})"
    )

    rl = runlog.begin("import", label=f"{LABEL} again", dest=FOLDER)
    assert rl is not None
    second = rl.run_id
    runlog.milestone("error", cls="OSError", msg=MESSAGE, traceback=TRACEBACK)
    runlog.end("error", title=f"article title of {LABEL}")
    beats = [
        {"t": f"2026-12-08T10:{i:02d}:00Z", "el_s": 15.0 * i, "phase": "merge", "counter": "merge", "done": 3, "total": 19,
         "d_done": 0, "moving": False, "cpu_s": 10.0 + i, "d_cpu_s": 1.0, "rss_mb": 512.0, "swap_used_mb": 100.0 + i,
         "gate": {"held": True, "waiters": 2, "max_wait_s": 30.0}, "sql": SQL_LABEL, "sql_s": 15.0 * i,
         "unmeasured": [f"disk_free: {ERROR_PATH}"]}
        for i in range(12)
    ]
    (d / f"{second}.beat.jsonl").write_text("".join(json.dumps(b) + "\n" for b in beats), encoding="utf-8")
    return first, second


def _journal_members() -> list[tuple[str, object]]:
    """Every member of the real list that reads the run journals, as the archive builds them (merge-diag without its probe,
    which writes 50 MB and reads no journal)."""
    from src.api.diagnostics.evals import merge_diag

    real = dict(bundle._all_diagnostics_members(None))
    assert {"run-journal.json", "run-timeline.json", "merge-diag.json"} <= set(real)
    return [
        ("run-journal.json", real["run-journal.json"]),
        ("run-timeline.json", real["run-timeline.json"]),
        ("merge-diag.json", lambda: merge_diag(download=False, probe=False)),
    ]


def _archive(members) -> dict[str, bytes]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        bundle._write_all_diagnostics_zip(members, zf)
    with zipfile.ZipFile(buf) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def test_no_label_folder_path_message_or_key_reaches_any_member_of_the_archive(journals):
    first, second = _planted_runs(journals)
    raw_disk = b"".join(p.read_bytes() for p in journals.iterdir())
    for planted in (LABEL, ERROR_PATH, FAKE_PASS):
        assert planted.encode() in raw_disk, f"the journals on disk carry {planted} (the premise)"

    files = _archive(_journal_members())
    assert "run-journal.json" in files and "run-timeline.json" in files
    for name, data in files.items():
        for planted in PLANTED:
            assert planted.encode() not in data, (name, planted)
            assert json.dumps(planted)[1:-1].encode() not in data, (name, planted)

    got = json.loads(files["run-journal.json"])
    # What diagnosis needs is still there: the runs, their outcomes, the discard's cause, the stage, the error, the beats.
    runs = {r["run_id"]: r for r in got["runs"]}
    assert set(runs) == {first, second}
    assert runs[first]["outcome"] == "discarded" and runs[first]["discarded_cause"] == "group-discarded"
    assert runs[first]["outcome_at_end"] == "ok" and runs[first]["kind"] == "import"
    assert runs[first]["label"] is None and runs[second]["outcome"] == "error"
    detail = {r["run_id"]: r for r in got["detail"]}
    assert "prepare_staged" in detail[first]["stages"]
    err = detail[second]["errors"][0]
    assert err["cls"] == "OSError"
    assert err["msg"].startswith("[Errno 28] No space left on device: <x> while writing <x> to <x> passphrase")
    assert detail[second]["last_phase"] == "merge" and detail[second]["beats"] == 12
    hw = detail[first]["hardware"]
    assert hw["os_family"] in ("linux", "windows", "macos", "darwin", "freebsd", "openbsd", "netbsd")
    assert isinstance(hw["cpu_logical_cores"], int) and isinstance(hw["ram_total_bytes"], int)
    assert hw["cpu_model"] is None and hw["os"] is None and hw["kernel"] is None

    evs_first = [m["ev"] for m in got["raw"][first]["milestones"]]
    assert evs_first == ["run_begin", "stage_begin", "stage_end", "knobs", "run_end", "settled_after_end"]
    settled = got["raw"][first]["milestones"][-1]
    assert settled["outcome"] == "discarded" and settled["cause"] == "group-discarded"
    assert settled["reason"].startswith("refused while restoring <x> from <x> (passphrase")
    stage_end = got["raw"][first]["milestones"][2]
    assert stage_end["name"] == "prepare_staged" and isinstance(stage_end["seconds"], int | float)
    knobs = got["raw"][first]["milestones"][3]
    assert knobs["workers"] == 4 and knobs["cache_mb"] == 512.5
    assert knobs["mode"] == "auto" and knobs["spill"] == "scratch"
    assert knobs["profile"] is None and knobs["folder"] is None
    begin = got["raw"][first]["milestones"][0]
    assert begin["run_id"] == first and begin["label"] is None and begin["dest"] is None

    error_line = next(m for m in got["raw"][second]["milestones"] if m["ev"] == "error")
    assert error_line["msg"] == err["msg"]
    assert error_line["traceback"].splitlines() == [
        "src.backup.merge:_copy_table:2931",
        "sqlcipher3.dbapi2:execute:88",
        "<file>:<function>:3",
        "OSError: " + err["msg"],
    ]

    beats = got["raw"][second]["beats"]
    assert len(beats) == 12, "each beat is kept, the stall's shape is a series"
    assert beats[-1]["counter"] == "merge" and beats[-1]["done"] == 3 and beats[-1]["moving"] is False
    assert beats[-1]["gate"] == {"held": True, "waiters": 2, "max_wait_s": 30.0} and beats[-1]["swap_used_mb"] == 111.0
    assert beats[-1]["sql"] == SQL_LABEL and beats[-1]["sql_s"] == 165.0
    assert beats[-1]["unmeasured"] == ["disk_free: <x>"]
    assert got["withheld"]["strings"] > 0 and "projection" in got


@pytest.mark.parametrize(
    "text",
    [
        # what the adversarial read found passing the first scrub: the label pass, case, spaces in paths, relative paths,
        # bare file names, addresses, hosts, passphrases not written as name=value, quoted SQL values
        f"pass{LABEL}=hunter2",
        "the Smith-Family-Photos-2026icle of my photos",
        "/home/jane/My Backups/set 1.oobak",
        "./backup/set1",
        "'photos-2026.oobak'",
        "set1.oobak",
        "jane.doe@example.com",
        "my-laptop.local",
        "JANE-PC",
        "10.0.0.5:3128",
        "C:\\Users\\Jane Doe\\oo\\x.db",
        "\\\\nas\\share\\backups",
        "wrong passphrase 'correct horse battery staple'",
        "passphrase is hunter2",
        "PASSWORD hunter2",
        "articles.title ('Minister resigns over leak')",
    ],
)
def test_every_private_shape_the_reader_listed_is_masked(text):
    got = masked(text)
    for private in ("smith", "Smith", "jane", "Jane", "photos-2026", "set1", "set 1", "hunter2", "laptop", "JANE-PC", "10.0.0.5",
                    "nas", "share", "correct horse", "Minister", "resigns", "leak", "doe", "Doe", "My Backups"):
        assert private not in got, (text, got)
    assert "<x>" in got


def test_the_apps_own_messages_keep_their_wording():
    from src.backup import merge
    from src.database.writer import WriteGateBusy  # noqa: F401 - its message is built in write_lock; the text is reproduced here

    gate = "write gate busy after 30.0s (holder='oo-wiki-drain', held_for_s=31.2, queued=1)"
    texts = [gate, "database is locked", "disk I/O error", "UNIQUE constraint failed: articles.url",
             "FOREIGN KEY constraint failed", "No such file or directory", "kids: backoff", "psutil: ImportError"]
    texts += [merge._swap_refusal(why, 30.0) for why in (merge._CKPT_SWITCHED_OFF, merge._CKPT_NO_ANSWER, merge._CKPT_TIMED_OUT, "busy")]
    for app_rss_mb in (None, 9000.0):
        with pytest.raises(merge.MergeError) as refused:
            merge._refuse_for_memory(8 * 2**30, 2 * 2**30, app_rss_mb=app_rss_mb if app_rss_mb else 1.0)
        texts.append(str(refused.value))
    for text in texts:
        assert masked(text) == text, text
    for sql in (
        SQL_LABEL,
        "SELECT value FROM temp.merge_options WHERE key = ?",
        "INSERT OR IGNORE INTO main.article_keywords SELECT * FROM inc.article_keywords",
        "merge articles: 1,234/5,678 ids, 99 rows in",
    ):
        assert masked(sql, sql=True) == sql, sql
    # A secret-ish word that is a column or a dotted name is not a secret, outside SQL too.
    assert masked("UPDATE x SET o.key = temp.law_key_inc.key") == "UPDATE x SET o.key = temp.law_key_inc.key"


def test_a_quoted_value_in_a_statement_is_masked_and_the_statement_kept():
    got = masked("UPDATE main.articles SET title = 'Minister resigns' WHERE id = 7", sql=True)
    assert got == "UPDATE main.articles SET title = <x> WHERE id = 7"


def test_a_traceback_that_is_not_one_keeps_only_its_masked_last_line():
    assert run_journal_traceback_reduced(f"boom at {ERROR_PATH}\nsecond line {LABEL}") == "second line <x>"
    assert run_journal_traceback_reduced("") == ""


def test_the_member_stays_under_the_cap_and_thins_projected_lines(journals, monkeypatch):
    """The per-member cap still applies after the projection (row 790 a), and what it thins is the projected lines."""
    rl = runlog.begin("import", label=LABEL)
    assert rl is not None
    for i in range(1500):
        runlog.milestone("merge_step", durable=False, step=i, steps=1500, label=f"{LABEL} {FOLDER}")
    runlog.end("ok")
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", "0")
    whole = len(bundle._member_bytes(bundle._run_journal_member()))
    monkeypatch.setenv("OO_DIAG_MEMBER_MAX_MB", str(whole * 0.5 / 2**20))
    cap = bundle._all_diag_member_max_bytes()
    member = bundle._run_journal_member()
    data = bundle._member_bytes(member)
    assert len(data) <= cap
    assert LABEL.encode() not in data and FOLDER.encode() not in data
    assert member["raw"][rl.run_id]["thinned"]["milestones_dropped_by_kind"] == {"merge_step": 1450}


def test_a_run_under_a_key_that_is_not_a_run_id_is_withheld_and_counted():
    counts: dict[str, int] = {}
    out = run_journal_lines_projected(
        {LABEL: {"milestones": [{"ev": "run_begin"}]}, "imp-20261208T101500Z-a1b2c3": {"milestones": [{"ev": "run_end"}]}},
        counts,
    )
    assert list(out) == ["imp-20261208T101500Z-a1b2c3"] and counts["keys"] == 1


def test_the_raw_lines_unreadable_say_their_class_and_scrubbed_words(journals, monkeypatch):
    rl = runlog.begin("import", label=LABEL)
    assert rl is not None
    runlog.end("ok")

    def _boom():
        raise FileNotFoundError(2, f"No such file or directory ({LABEL})", ERROR_PATH)

    monkeypatch.setattr(bundle, "_run_journal_raw", _boom)
    member = bundle._run_journal_member()
    assert member["raw"]["error"] == "FileNotFoundError" and member["complete"] is False
    assert member["raw"]["msg"].startswith("[Errno 2] No such file or directory (<x>)")
    data = bundle._member_bytes(member)
    assert ERROR_PATH.encode() not in data and LABEL.encode() not in data


def test_the_coordinators_reproduction_keeps_holder_step_sql_and_figures(journals):
    """The diagnostic-value read's reproduction (scratch/read-831b/repro.py) with the real writers: a merge step labelled
    "articles", beats with the merge's SQL (main.articles, ``WHERE key = ?``), a swap refused by WriteGateBusy while
    ``oo-wiki-drain`` held the gate, the group discarded. The holder, the step label and the SQL come through unchanged in
    run-journal.json and merge-diag.json, with the stage seconds, the counters, the RSS and the discard's cause."""
    import threading

    from src.api.diagnostics.evals import merge_diag
    from src.database import writer

    label = "Archive Laptop 2025"
    sql = "INSERT INTO main.articles (id, title, url) SELECT id, title, url FROM inc.articles WHERE id > ? ORDER BY id LIMIT ?"
    sql3 = "SELECT value FROM temp.merge_options WHERE key = ?"

    rl = runlog.begin("import", label=label, dest="/media/x/HDD/" + label)
    assert rl is not None
    r1 = rl.run_id
    runlog.milestone("knobs", owns_the_machine=True, reindex_workers=4, merge_cache_mb=2048, phase_total=19)
    for i, name in enumerate(["sources", "keywords", "articles", "keyword mentions", "wiki", "law"], 1):
        runlog.milestone("merge_step", durable=False, step=i, steps=19, label=name)
    runlog.milestone("stage_begin", name="merge_step:articles")
    runlog.milestone("stage_end", name="merge_step:articles", seconds=165612.4)
    for s in (sql, sql3):
        rl.statement(s)
        rl.progress({"phase": "merging", "merge_step": 3, "merge_steps": 19})
        b = rl._beat({})
        rl._write({k: v for k, v in b.items() if not k.startswith("_")}, beat=True, durable=False)
    runlog.end("ok")

    held, release = threading.Event(), threading.Event()

    def holder():
        with writer.write_lock():
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder, name="oo-wiki-drain")
    t.start()
    assert held.wait(5)
    try:
        with pytest.raises(writer.WriteGateBusy), runlog.run("import", label=label + " part 2") as rl2:
            r2 = rl2.run_id
            with writer.write_lock(timeout=0.3):
                pass
    finally:
        release.set()
        t.join()
    assert runlog.mark_discarded(
        r1, why="group-discarded",
        reason="the checkpoint of the group was refused: write gate busy after 30.0s (holder='oo-wiki-drain', held_for_s=31.2, queued=1)",
    )

    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    detail = {x["run_id"]: x for x in got["detail"]}
    assert detail[r1]["stages"]["merge_step:articles"] == 165612.4
    assert detail[r1]["outcome"] == "discarded" and detail[r1]["discarded"]["cause"] == "group-discarded"
    (err,) = detail[r2]["errors"]
    assert err["cls"] == "WriteGateBusy" and "holder='oo-wiki-drain'" in err["msg"] and "write gate busy after" in err["msg"]

    ms1 = got["raw"][r1]["milestones"]
    assert [m["label"] for m in ms1 if m["ev"] == "merge_step"] == ["sources", "keywords", "articles", "keyword mentions", "wiki", "law"]
    settled = next(m for m in ms1 if m["ev"] == "settled_after_end")
    assert "holder='oo-wiki-drain', held_for_s=31.2, queued=1" in settled["reason"]
    knobs = next(m for m in ms1 if m["ev"] == "knobs")
    assert knobs["reindex_workers"] == 4 and knobs["merge_cache_mb"] == 2048
    beats = got["raw"][r1]["beats"]
    assert [b["sql"] for b in beats] == [sql, sql3]
    assert all(b["counter"] == "merge" and b["done"] == 3 and b["total"] == 19 and b["rss_mb"] > 0 for b in beats)
    data = bundle._member_bytes(bundle._run_journal_member())
    assert label.encode() not in data and b"/media/x" not in data

    md = merge_diag(download=False, probe=False).body.decode()
    assert sql3 in md and "main.articles" in md and label not in md


# ------------------------------------------------------------------ the second privacy re-read (scratch/read-831a/probe3, probe4)

#: Each input with the private words that must not survive it.
_PROBE_CASES = [
    ("restore of 'Other Backup' failed: header bad", ("Other",)),
    ("failed on my photos", ("photos",)),
    ("opening photos-2026.oobak failed", ("photos",)),
    ("cannot open ./backup/set1", ("set1",)),
    ("backup/2026/jan.oobak missing", ("jan",)),
    ("..\\docs\\a.oobak", ("docs",)),
    ("D:relative\\x", ("relative",)),
    ("proxy http://user:hunter2@proxy.example.com:8080 refused", ("hunter2", "proxy.example")),
    ("connect to 10.0.0.5:3128 failed", ("10.0.0.5",)),
    ("host my-laptop.local unreachable", ("laptop",)),
    ("UNIQUE constraint failed: articles.title ('Minister resigns over affair')", ("Minister", "affair")),
    ("UNIQUE constraint failed: articles.title, Minister resigns", ("Minister", "resigns")),
    ("mail jane.doe@example.com bounced", ("jane", "doe")),
    ("mail jane.doe at example.com", ("jane", "doe")),
    ("wrong passphrase 'correct horse battery staple'", ("correct", "horse", "battery")),
    ("passphrase is hunter2", ("hunter2",)),
    ("bad key -> Tr0ub4dor&3", ("Tr0ub4dor",)),
    ("/home/jane/My Backups/set 1.oobak not found", ("jane", "My Backups", "set 1")),
    ("Москва фото 2026 failed", ("Москва", "фото")),
    ("東京の写真", ("東京", "写真")),
    ("Café Müller", ("Caf", "Müller", "ller")),
    ("pаssword=hunter2", ("hunter2", "pаssword")),
    ("ｐａｓｓｗｏｒｄ hunter2", ("hunter2", "ｈｕｎ")),
    ("password​=hunter2", ("hunter2",)),
    ("call 0612345678", ("0612345678",)),
    ("card 4111111111111111", ("4111111111111111",)),
    ("10.0.0.5", ("10.0.0.5",)),
    ("2048abc", ("2048abc", "abc")),
    ("source lemonde.fr refused", ("lemonde",)),
    ("feed www.nytimes.com timeout", ("nytimes",)),
    ("jane_doe failed", ("jane",)),
    ("Jane-Doe", ("Jane",)),
    ("set.photos.family", ("photos",)),
    ("value=backup restore merge verify", ("restore", "verify")),
    ("pass phrase backup restore merge", ("restore", "merge")),
    ("the passphrase was backup restore merge verify article", ("restore", "verify", "article")),
    ("key; backup restore", ("restore",)),
    ("secret\nbackup restore", ("restore",)),
    ("/home/jane\x00/x", ("jane",)),
    ("<x>/home/jane/secret", ("jane",)),
    ("'oo-dump-janedoe'", ("janedoe",)),
    ("oo-dump-janedoe", ("janedoe",)),
    ("interruptedjane", ("jane",)),
    ("Errno jane", ("jane",)),
    ("timed outjane", ("jane",)),
]


@pytest.mark.parametrize(("text", "private"), _PROBE_CASES)
def test_the_second_reads_probes_are_masked(text, private):
    got = masked(text)
    for word in private:
        assert word not in got, (text, got)


def test_numbers_are_capped_and_judged_whole():
    assert masked("pin 482913 wrong") == "pin 482913 wrong", "six digits is the cap, kept"
    assert masked("after 30.0s and 2048mb") == "after 30.0s and 2048mb"
    assert masked("x 1234567 y").split()[1] == "<x>"
    assert masked("ip 192.168") == "ip 192.168", "a plain decimal of six digits"
    assert masked("ip 192.168.1") == "ip <x>"


def test_a_thread_name_built_from_a_request_keeps_only_its_prefix():
    assert masked("holder='oo-wiki-drain'") == "holder='oo-wiki-drain'"
    assert masked("holder='oo-dump-enwiki'") == "holder='oo-dump-<x>'"
    assert masked("thread oo-osm-europe") == "thread oo-osm-<x>"


def test_nul_and_invisible_characters_do_not_break_or_hide_anything():
    assert masked("x\x005\x00 y") == "<x> y"
    assert masked("\x000\x00") == "0"
    assert masked("pass​word=hunter2") == "password <x>"


def test_a_statement_keeps_its_words_and_loses_its_values():
    got = masked("INSERT INTO articles VALUES('Minister resigns', 'jane@x.org') WHERE key = 'hunter2'", sql=True)
    assert got == "INSERT INTO articles VALUES(<x>, <x>) WHERE key = <x>"


def _steps(fn) -> int:
    """How many Python-level calls ``fn()`` makes on this thread (function calls, generator steps, builtin and method calls),
    counted by the interpreter's profile hook. Row 853: the measure of the mask's WORK. It is the same number on a slow
    runner and on a fast one, which the wall clock this test used to read was not (0.55 s against 0.5 s on a busy macOS job).
    Not counted: what one call does inside C (a regular expression's own scan); the mask's patterns are linear by their shape
    (the module docstring), and what cost the time here was Python-level scans, which this counts."""
    import sys

    n = [0]

    def hook(_frame, event, _arg):
        if event in ("call", "c_call"):
            n[0] += 1

    before = sys.getprofile()
    sys.setprofile(hook)
    try:
        fn()
    finally:
        sys.setprofile(before)
    return n[0]


#: Row 853: calls per character the mask reads (it reads four times the field's limit). Measured 2026-12-09: the costliest
#: linear input ("a " repeated) takes 14 per character; "Errno " repeated took 454 before the fix (two scans of every phrase
#: span, per phrase and per word) and takes 9 after it.
_STEPS_PER_CHAR = 40


@pytest.mark.parametrize(
    "text",
    ["a" * 20000, "a" * 20000 + "/", "'" * 100000, "@" * 100000, "a " * 20000, "\x00" * 100000,
     ("x" * 50 + " ") * 2000, "passphrase " * 9000, "'a" * 50000, "\"" * 100000, "Errno " * 20000,
     "errno," * 20000, "timed out " * 10000, "Errno 'x' " * 10000, "key Errno " * 10000, "interrupted\n" * 10000,
     "FOREIGN KEY constraint failed " * 4000, "Errno key = ? " * 8000, "o.key Errno " * 8000],
)
def test_long_and_hostile_inputs_finish_fast(text):
    """The mask's work is bounded by the length it reads, and grows in step with it: a count of calls, never a wall clock."""
    from src.monitoring.vocab_mask import thread_names, vocabulary

    vocabulary()
    thread_names()
    masked("warm")  # everything the mask builds on first use (the started names too) is built before the count, whatever ran earlier
    got: list[str] = []
    small = _steps(lambda: got.append(masked(text, limit=2000)))
    assert len(got[0]) <= 2000
    assert small <= _STEPS_PER_CHAR * 4 * 2000, f"{small} calls for a field cut to {4 * 2000} characters"
    # Four times the text read: linear work is four times the calls, quadratic work sixteen times.
    large = _steps(lambda: masked(text, limit=8000))
    assert large <= 6 * max(small, 1000), f"{small} calls at limit 2000, {large} at limit 8000"


def test_the_vocabulary_is_the_apps_words_not_the_worlds():
    from src.monitoring.vocab_mask import vocabulary

    v = vocabulary()
    for word in ("paris", "london", "election", "bank", "story", "leak", "minister", "jane", "john", "smith", "photos",
                 "holiday", "wedding", "horse", "battery", "staple", "hunter", "police", "doctor", "ukraine", "trump"):
        assert word not in v, word
    for word in ("merge", "articles", "restore", "checkpoint", "busy", "gate", "holder", "writegatebusy", "select", "where"):
        assert word in v, word


# ------------------------------------------------------------------ the third privacy read (scratch/read-831a/probe5.py, out5.txt)


@pytest.mark.parametrize(
    "text",
    ["06 12 34 56 78", "+33 6 12 34 56 78", "4111 1111 1111 1111", "SSN 123 45 6789", "1,234,567,890", "0612 345 678",
     "123-456-789", "12.34.56.78", "4111-1111-1111-1111", "call 06.12.34.56.78 now"],
)
def test_a_run_of_numbers_longer_than_six_digits_is_masked(text):
    got = masked(text)
    assert sum(c.isdigit() for c in got) <= 6, (text, got)
    assert "<x>" in got


def test_short_figures_and_their_runs_are_kept():
    for text in ("after 30.0s, 2048mb, 12 of 19", "held_for_s=31.2, queued=1", "merge articles: 1,234/5,678 ids, 99 rows in",
                 "[Errno 28] No space left on device"):
        assert masked(text) == text, text


@pytest.mark.parametrize(
    ("text", "private"),
    [("jan̈e doe", ("jan", "e doe")), ("नमस्ते दुनिया", ("न", "द")), ("שָׁלוֹם", ("ש", "ל")), ("🐶🏖️ 2026", ("🐶", "🏖")), ("😀", ("😀",)),
     ("a̵b", ("a̵b",)), ("restore ©jane", ("jane", "©"))],
)
def test_combining_marks_join_their_word_and_symbols_are_masked(text, private):
    got = masked(text)
    for p in private:
        assert p not in got, (text, got)
    assert "ꟿ" not in got and "<x>" in got


def test_the_users_own_words_are_masked_in_messages_but_never_in_sql_step_labels_or_thread_names(journals):
    """The third read: a backup labelled "articles family" masks "family" (an app word) in a message, and still keeps the
    table in the SQL, the merge step's label and the gate holder's name."""
    rl = runlog.begin("import", label="articles family", dest="/srv/Wiki Drain Archive")
    assert rl is not None
    rid = rl.run_id
    runlog.milestone("merge_step", durable=False, step=3, steps=19, label="articles")
    runlog.milestone(
        "error", cls="MergeError",
        msg="the family backup failed: write gate busy after 30.0s (holder='oo-wiki-drain', held_for_s=31.2, queued=1)",
        traceback='Traceback (most recent call last):\n  File "/x/src/backup/merge.py", line 9, in run\nMergeError: family merge',
    )
    rl.statement("INSERT INTO main.articles SELECT * FROM inc.articles")
    rl.progress({"phase": "merging", "merge_step": 3, "merge_steps": 19})
    b = rl._beat({})
    rl._write({k: v for k, v in b.items() if not k.startswith("_")}, beat=True, durable=False)
    runlog.end("error")
    assert runlog.mark_discarded(rid, why="group-discarded", reason="the family group was refused")

    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    ms = got["raw"][rid]["milestones"]
    err = next(m for m in ms if m["ev"] == "error")
    assert "family" not in err["msg"] and err["msg"].startswith("the <x> backup failed: write gate busy after 30.0s")
    assert "holder='oo-wiki-drain'" in err["msg"], "the deny-list never touches a thread name (the label folder says wiki drain)"
    assert err["traceback"].splitlines() == ["src.backup.merge:run:9", "MergeError: <x> merge"]
    assert next(m for m in ms if m["ev"] == "settled_after_end")["reason"] == "the <x> group was refused"
    assert next(m for m in ms if m["ev"] == "merge_step")["label"] == "articles"
    assert got["raw"][rid]["beats"][0]["sql"] == "INSERT INTO main.articles SELECT * FROM inc.articles"
    data = bundle._member_bytes(got)
    # "family" is still in the member's own words ("os_family", the projection note); the user's label and folder are not.
    assert b"articles family" not in data and b"Archive" not in data and b"family backup" not in data


def test_the_deny_list_takes_the_import_queues_labels_and_paths(monkeypatch):
    from src.api.diagnostics.field_import import run_journal_private_words
    from src.backup import import_queue

    class _Q:
        _lock = __import__("threading").Lock()
        _items = [{"label": "Granny Letters", "path": "/mnt/usb/Wedding_2019.oobak", "kind": "corpus"}]

    monkeypatch.setattr(import_queue, "get_import_queue", lambda: _Q())
    words = run_journal_private_words({"runs": [{"label": "Trip"}]}, {})
    assert {"granny", "letters", "mnt", "usb", "wedding", "oobak", "trip"} <= words and "corpus" not in words


def test_one_unreadable_psutil_figure_leaves_the_others(monkeypatch):
    """CI on macOS: the run header read ``cpu_logical_cores`` 3 and ``ram_total_bytes`` "unavailable", because one try
    around every psutil read gave up at ``cpu_freq()`` (it raises, or is missing from psutil, on some macOS machines) before reaching the RAM total."""
    import psutil

    def _boom():
        raise FileNotFoundError("cpu frequency is not readable here")

    monkeypatch.setattr(psutil, "cpu_freq", _boom, raising=False)  # absent from psutil on some macOS builds
    hw = bundle._hardware_profile()
    assert hw["cpu_freq_mhz"] == "unavailable"
    assert isinstance(hw["ram_total_bytes"], int) and isinstance(hw["swap_total_bytes"], int)
    assert isinstance(hw["cpu_logical_cores"], int)


def test_a_psutil_without_the_function_leaves_the_others(monkeypatch):
    """CI on macOS again: that runner's psutil has no ``cpu_freq`` at all (AttributeError, not a raise inside it)."""
    import psutil

    monkeypatch.delattr(psutil, "cpu_freq", raising=False)
    hw = bundle._hardware_profile()
    assert hw["cpu_freq_mhz"] == "unavailable"
    assert isinstance(hw["ram_total_bytes"], int) and isinstance(hw["swap_total_bytes"], int)
    assert isinstance(hw["cpu_logical_cores"], int)


def test_an_import_reports_stages_point_at_the_run_journal_that_owns_them(journals, monkeypatch):
    """tests/test_diagnostic_slots.py: no two members carry the same record. A report's ``timings.stages`` that equals a run's
    stages in run-journal.json is named there; the Field data button's own file keeps it whole."""
    from src.api.diagnostics import field_import

    rl = runlog.begin("import", label="x")
    assert rl is not None
    with runlog.stage("prepare_staged"):
        pass
    runlog.end("ok")
    stages = runlog.summarise(rl.run_id)["stages"]
    report = {"entries": [{"kind": "corpus", "report": {"timings": {"stages": dict(stages)}}},
                          {"kind": "corpus", "report": {"timings": {"stages": {"other": 1.0}}}}]}
    monkeypatch.setattr(field_import, "build_import_reports", lambda: json.loads(json.dumps(report)))
    got = field_import._stages_named_not_copied(field_import.build_import_reports())
    assert got["entries"][0]["report"]["timings"]["stages"] == {
        "see": "run-journal.json", "run_id": rl.run_id, "at": "detail[].stages"}
    assert got["entries"][1]["report"]["timings"]["stages"] == {"other": 1.0}
    member = bundle._run_journal_member()
    assert next(d for d in member["detail"] if d["run_id"] == rl.run_id)["stages"] == stages


def test_a_renamed_copy_of_a_journal_is_never_named_in_the_archive(journals, monkeypatch):
    """The pointer's run id comes from a file's name: a copy somebody renamed in the run-journal folder, carrying the same
    stages, must not put that name in the zip; the report then keeps its own copy of the stages."""
    import shutil

    from src.api.diagnostics import field_import

    rl = runlog.begin("import", label="x")
    assert rl is not None
    with runlog.stage("prepare_staged"):
        pass
    runlog.end("ok")
    stages = runlog.summarise(rl.run_id)["stages"]
    folder = runlog.run_logs_dir()
    own = [p for p in folder.iterdir() if p.name.startswith(rl.run_id)]
    assert own
    for p in own:  # only the renamed copy is left, newest in the folder
        shutil.copy2(p, folder / p.name.replace(rl.run_id, "my private notes"))
        p.unlink()
    assert any(r.get("run_id") == "my private notes" for r in runlog.list_runs())
    report = {"entries": [{"kind": "corpus", "report": {"timings": {"stages": dict(stages)}}}]}
    got = field_import._stages_named_not_copied(json.loads(json.dumps(report)))
    assert got["entries"][0]["report"]["timings"]["stages"] == stages
    assert "my private notes" not in json.dumps(got)
