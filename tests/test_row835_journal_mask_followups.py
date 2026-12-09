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


# ------------------------------------------------------------------------------------------------- positions (privacy read)
# THE RULE: a span (a fixed phrase, the end of a secret-ish word) is computed on the text it is applied to. Lower-casing can
# lengthen a text, so a position found in a lowered copy is not that position in the original. The words below are
# placeholders that are in no vocabulary.
LONGER_WHEN_LOWERED = "İ"
PRIVATE_WORDS = ("janedoe", "Quuxberg", "fnordsen", "WIBBLETHORPE", "zzyzxville")


def _pieces(word: str) -> set[str]:
    w = word.lower()
    return {w[i:i + 4] for i in range(len(w) - 3)}


def _assert_nothing_private(text: str, got: str) -> None:
    low = got.lower()
    for word in PRIVATE_WORDS:
        for piece in _pieces(word):
            assert piece not in low, (text, got, piece)


def test_the_placeholders_are_in_no_phrase_and_the_character_does_lengthen():
    assert len(LONGER_WHEN_LOWERED.lower()) > 1
    phrases = " ".join(vocab_mask.FIXED_PHRASES).lower()
    assert not any(piece in phrases for w in PRIVATE_WORDS for piece in _pieces(w))
    assert all(w.lower() not in vocab_mask.vocabulary() for w in PRIVATE_WORDS)


@pytest.mark.parametrize(
    "text",
    [
        LONGER_WHEN_LOWERED * 20 + " database is locked Quuxberg janedoe",
        LONGER_WHEN_LOWERED * 6 + " timed out janedoe",
        f"janedoe {LONGER_WHEN_LOWERED * 9} No such file or directory /srv/fnordsen/zzyzxville.db",
        # mixed scripts: Greek with a final sigma, Cyrillic, a sharp s, fullwidth letters, beside the lengthening capital
        f"ΟΔΟΣ {LONGER_WHEN_LOWERED * 5} Привет Straße ＷＩＢＢＬＥ database is locked WIBBLETHORPE Quuxberg",
        f"{LONGER_WHEN_LOWERED * 12} pass phrase fnordsen then janedoe",
        f"{LONGER_WHEN_LOWERED * 8} Traceback (most recent call last) zzyzxville",
    ],
)
def test_a_phrase_after_a_character_that_lengthens_when_lowered_keeps_only_itself(text):
    for deny in (frozenset(), private_words("Quuxberg archive")):
        _assert_nothing_private(text, masked(text, deny=deny))
    assert "<x>" in masked(text)


def test_a_phrase_is_still_kept_where_it_stands_beside_such_a_character():
    assert masked(f"{LONGER_WHEN_LOWERED * 7} database is locked janedoe") == "<x> database is locked <x>"
    assert vocab_mask._lowered("AB" + LONGER_WHEN_LOWERED + "C") == "ab" + LONGER_WHEN_LOWERED + "c"


def test_seeded_random_texts_of_private_words_phrases_and_lengthening_characters_keep_no_private_piece():
    import random

    rng = random.Random(835)
    fillers = (LONGER_WHEN_LOWERED, LONGER_WHEN_LOWERED * 3, "ẞ", "Σ", "ﬁ", "㏏", "½", "'", '"', " ", "  ", ": ", "-", "/")
    parts = (*PRIVATE_WORDS, *vocab_mask.FIXED_PHRASES, "pass phrase", "holder='import-queue'", "write gate busy after 30.0s")
    deny = private_words(*PRIVATE_WORDS[:2])
    for _ in range(400):
        text = "".join(
            rng.choice(fillers) * rng.randint(0, 4) + " " * rng.randint(0, 1) + rng.choice(parts) + " " * rng.randint(0, 1)
            for _ in range(rng.randint(2, 9))
        )
        _assert_nothing_private(text, masked(text))
        _assert_nothing_private(text, masked(text, deny=deny))


@pytest.mark.parametrize(
    "text",
    ["thread oo-llmbatch_2 held", "backup 'oo-llmbatch_2' failed", "the oo-collect_0 of it"],
)
def test_a_name_this_row_adds_is_kept_nowhere_but_the_holder_slot(text):
    assert "llmbatch" not in masked(text) and "collect_0" not in masked(text)
    assert masked(GATE.format("oo-llmbatch_2")) == GATE.format("oo-llmbatch_<x>")


def test_the_archive_member_keeps_no_piece_of_a_label_that_lengthens_when_lowered(journals):
    label = f"{LONGER_WHEN_LOWERED * 6} zzyzxville"
    rl = runlog.begin("import", label="fnordsen", dest="/srv/backups")
    assert rl is not None
    rid = rl.run_id
    runlog.milestone("error", cls="MergeError", msg=f"{label[:6]} database is locked {label[7:]} Quuxberg")
    runlog.end("error")
    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    msg = next(m for m in got["raw"][rid]["milestones"] if m["ev"] == "error")["msg"]
    assert msg == "<x> database is locked <x>"
    data = bundle._member_bytes(got).decode("utf-8").lower()
    # The member's own notes are English prose, so pieces of five letters are looked for here.
    assert not any(w[i:i + 5] in data for w in ("zzyzxville", "quuxberg") for i in range(len(w) - 4))
