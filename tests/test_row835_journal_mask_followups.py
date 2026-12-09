"""Row 835: follow-ups to the run-journal mask (row 831, ``src.monitoring.vocab_mask``).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

(a) The write gate names its holder (``holder='import-queue'``), and only the ``oo-`` names were on the allow-list: every
other name the app gives a thread was ``<x>``, so the Diagnostics zip did not say who held the gate. The names are now read
from the source (``build_started_names``) and kept in that one place. The sweep here walks ``src/`` on its own and fails
naming a thread whose name the mask would not keep.

(b) The label deny-list also masks the label's words inside the app's own sentences. That is NOT undone: the mask reads the
finished text, where an app word and a label's word are the same characters. The tests below pin the opposite, the two places
where the app's own text was kept without asking the deny-list and a label that IS that text passed: a thread name and a
fixed phrase.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from src.api.diagnostics import bundle
from src.backup import runlog
from src.monitoring import vocab_mask
from src.monitoring.vocab_mask import build_started_names, masked, private_words

SRC = Path(vocab_mask.__file__).resolve().parent.parent
GATE = "write gate busy after 30.0s (holder={!r}, held_for_s=31.2, queued=1)"
#: A ``name=`` that is a variable the sweep cannot read, each with why that is fine. A new one fails the sweep until it is
#: a literal or is listed here with its reason.
REVIEWED_VARIABLE_NAMES = {
    ("api/detached_stream.py", "name"): "detached()'s own parameter; its callers' literals are swept as detached(name=...)",
}


def _swept() -> tuple[set[str], set[str], set[str], list[str]]:
    """``(whole, prefixes, pools, unread)`` from every call in ``src/`` that names a thread: ``name=`` handed to a callable
    called ``...Thread``, ``...Timer`` or ``detached``, any ``thread_name_prefix=``, and ``<thread or timer>.name = ...``."""
    whole: set[str] = set()
    prefixes: set[str] = set()
    pools: set[str] = set()
    unread: list[str] = []
    for f in sorted(SRC.rglob("*.py")):
        rel = f.relative_to(SRC).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8"))
        consts = {
            t.id: n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        named: list[tuple[ast.AST, set[str], int]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                for kw in node.keywords:
                    if kw.arg == "thread_name_prefix":
                        named.append((kw.value, pools, node.lineno))
                    elif kw.arg == "name" and (fn.endswith(("Thread", "Timer")) or fn == "detached"):
                        named.append((kw.value, whole, node.lineno))
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                t = node.targets[0]
                if (
                    isinstance(t, ast.Attribute) and t.attr == "name" and isinstance(t.value, ast.Name)
                    and any(w in t.value.id.lower() for w in ("thread", "timer", "worker"))
                ):
                    named.append((node.value, whole, node.lineno))
        for value, into, line in named:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                into.add(value.value)
            elif isinstance(value, ast.Name) and value.id in consts:
                into.add(consts[value.id])
            elif isinstance(value, ast.JoinedStr) and isinstance(value.values[0], ast.Constant):
                prefixes.add(str(value.values[0].value))
            elif (rel, ast.unparse(value)) not in REVIEWED_VARIABLE_NAMES:
                unread.append(f"src/{rel}:{line}: name={ast.unparse(value)}")
    return whole, prefixes, pools, unread


def test_every_thread_the_source_names_is_kept_where_the_gate_names_its_holder():
    whole, prefixes, pools, unread = _swept()
    assert not unread, f"a thread is named by something the mask cannot read from the source: {unread}"
    assert {"import-queue", "import-prestage", "reindex-job", "oo-wiki-drain"} <= whole and "oo-collect" in pools
    assert "bgjob-" in prefixes and "oo-dump-" in prefixes
    masked_away = [n for n in sorted(whole) if masked(GATE.format(n)) != GATE.format(n)]
    assert not masked_away, f"thread names of src/ the Diagnostics zip would write as <x>: {masked_away}"
    for p in sorted(pools):
        assert masked(GATE.format(f"{p}_3")) == GATE.format(f"{p}_3"), p
    for p in sorted(prefixes):
        # The tail of a built name comes from a request ("oo-dump-{key}"): never kept, whatever it is.
        assert masked(GATE.format(f"{p}janedoe")) == GATE.format(p + "<x>"), p


def test_the_names_are_read_from_each_shape_the_source_uses(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text(
        "import threading\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        '_NAME = "const-named"\n'
        'threading.Thread(target=f, name="plain-one", daemon=True)\n'
        "threading.Thread(target=f, name=_NAME)\n"
        'threading.Thread(target=f, name=f"built-{key}")\n'
        'ThreadPoolExecutor(max_workers=2, thread_name_prefix="pool-one")\n'
        "timer = threading.Timer(1.0, f)\n"
        'timer.name = "timer-one"\n'
        'entry.name = "not-a-thread"\n'
        'Article(name="not-a-thread-either")\n'
        'threading.Thread(target=f, name="has space")\n',
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "broken.py").write_text('threading.Thread(name="never-read"\n', encoding="utf-8")
    whole, prefixes, pools = build_started_names(tmp_path)
    assert whole == {"plain-one", "const-named", "timer-one"}
    assert prefixes == ("built-",) and pools == {"pool-one"}


@pytest.mark.parametrize(
    "text",
    [
        GATE.format("jane-doe"),  # not a name of the source
        GATE.format("import-queue-jane"),
        GATE.format("Import-Queue"),
        "backup 'import-queue' failed",  # a quoted value anywhere else is a user's until shown otherwise
        "stakeholder='import-queue'",
        "x_holder='import-queue'",
        "holder= 'import-queue'",
        "holder='import-queue",  # an unclosed quote
        "the import-queue of jane",
        "holder='oo-collect_12345'",
        "holder='oo-collect_jane'",
    ],
)
def test_outside_the_holder_slot_and_for_unknown_names_nothing_new_is_kept(text):
    got = masked(text)
    assert "import-queue" not in got.lower() and "jane" not in got and "12345" not in got, got
    assert "<x>" in got


LABELS_THAT_ARE_APP_TEXT = [
    "oo-wiki-drain",  # a thread name: passed whole before row 835
    "oo-dump-enwiki",
    "import-queue",
    "volume-backup",  # a thread name that is also a vocabulary word
    "interrupted",  # a fixed phrase: passed as the phrase before row 835
    "Permission denied",
    "database is locked",
    "timed out",
    "articles",  # a table (row 831's case, kept here beside the new ones)
]


@pytest.mark.parametrize("label", LABELS_THAT_ARE_APP_TEXT)
def test_a_label_that_is_an_allow_listed_text_does_not_pass_where_a_label_is_written(label):
    deny = private_words(label)
    for text in (
        f"the {label} backup failed",
        f"backup {label!r} failed",
        f'restoring "{label}": refused',
        f"import of {label}: write gate busy after 30.0s",
        f"refused (holder={label!r})",
        f"[Errno 13] {label}",
    ):
        got = masked(text, deny=deny)
        assert label.lower() not in got.lower(), (text, got)
        for word in label.replace("-", " ").split():
            if word not in ("oo", "is", "out"):
                assert word.lower() not in got.lower().replace("<x>", " "), (text, got)
        assert "<x>" in got


def test_the_holder_is_still_named_beside_labels_that_only_share_a_word():
    # A folder "Wiki Drain Archive" and a label "import 2026-12": neither is the thread's name.
    deny = private_words("import 2026-12", "/srv/Wiki Drain Archive")
    assert masked(GATE.format("oo-wiki-drain"), deny=deny) == GATE.format("oo-wiki-drain")
    assert masked(GATE.format("import-queue"), deny=deny) == GATE.format("import-queue")
    assert masked(GATE.format("oo-dump-enwiki"), deny=deny) == GATE.format("oo-dump-<x>")
    # A phrase none of whose words is a label's word keeps its wording; one that shares a word is judged word by word.
    assert masked("database is locked", deny=deny) == "database is locked"
    assert masked("FOREIGN KEY constraint failed", deny=deny) == "FOREIGN KEY constraint failed"
    assert masked("database is locked", deny=private_words("my database")) == "<x> is locked"
    assert masked("FOREIGN KEY constraint failed", deny=private_words("foreign press")) == "<x> KEY <x>"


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


@pytest.mark.parametrize("label", ["oo-wiki-drain", "import-queue", "interrupted"])
def test_the_archive_member_carries_no_label_that_is_a_thread_name_or_a_phrase(journals, label):
    """Through the real writers and the member's own builder: the label is withheld where a label is written (``run_begin``,
    ``runs[].label``) and masked in the message and the reason that quote it, while another thread's name stays."""
    other = "import-queue" if label != "import-queue" else "reindex-job"
    rl = runlog.begin("import", label=label, dest="/srv/backups")
    assert rl is not None
    rid = rl.run_id
    runlog.milestone("error", cls="MergeError", msg=f"the {label} backup failed ({label!r}): " + GATE.format(other))
    runlog.end("error")
    assert runlog.mark_discarded(rid, why="group-discarded", reason=f"the {label} group was refused")

    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    ms = got["raw"][rid]["milestones"]
    assert next(m for m in ms if m["ev"] == "run_begin").get("label") is None
    assert all(r.get("label") is None for r in got["runs"])
    msg = next(m for m in ms if m["ev"] == "error")["msg"]
    assert msg == "the <x> backup failed (<x>): " + GATE.format(other)
    assert next(m for m in ms if m["ev"] == "settled_after_end")["reason"] == "the <x> group was refused"
    assert label.encode() not in bundle._member_bytes(got).replace(other.encode(), b"")
