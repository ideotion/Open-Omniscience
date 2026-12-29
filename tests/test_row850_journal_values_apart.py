"""Row 850: a run journal's writers hand over the sentence and its values apart, and the mask masks every value unread.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before this row a writer handed the run journal one finished sentence, and the mask of the Diagnostics zip
(``src.monitoring.vocab_mask``) guessed which of its words were the app's: a value that is also an app word, and that no
label, folder or file name holds, left as that word (the mask's stated limit). ``src.monitoring.sentence.said`` keeps where
each value stands, the journal writes those positions beside the text (``msg`` and ``msg_values``), and the mask writes
``<x>`` there whatever stands there.

What these tests hold:

* the text a writer makes, and the text on disk, are what they were (the user reads their own journal as before);
* a text WITH values never shows a word the same text shows WITHOUT them (so nothing leaves that was masked before), over
  the strings of the row 831 and row 835 tests, seeded value placements included; and a text with no values is written
  exactly as before;
* the positions never leave the machine, in the Diagnostics zip or in the Field data file;
* the writers stay converted: no interpolated text is handed to the journal directly; 139 raise sites of the import and
  export path say their sentences with ``said``; what a reading of the source can see as left is a table at the end, to
  the count, and what that reading cannot see (a message built by a helper or handed on in a variable) is a second table.
"""

from __future__ import annotations

import ast
import copy
import json
import pickle
import random
import re
import threading
from pathlib import Path

import pytest

import tests.test_row831_bundle_run_journal_projected as row831
import tests.test_row835_journal_mask_followups as row835
from src.api.diagnostics import bundle
from src.api.diagnostics.field_import import (
    build_run_journal,
    run_journal_lines_projected,
    run_journal_record_projected,
)
from src.backup import runlog
from src.monitoring import sentence, vocab_mask
from src.monitoring.secret_scrub import record_text
from src.monitoring.sentence import Sentence, joined, judged, said
from src.monitoring.vocab_mask import masked, private_words

ROOT = Path(__file__).resolve().parents[1]
#: Words that are in the app's vocabulary (so the mask kept them as the app's own) and that a user can name a backup, a
#: folder or a file.
APP_WORDS_A_USER_CAN_TYPE = ("write", "family", "gate", "articles", "import", "backup")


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


def _words(out: str) -> list[str]:
    return re.findall(r"\w+", out.replace(vocab_mask.MASK, " "))


def _shows_no_more(new: str, old: str) -> bool:
    """Whether every word ``new`` shows is shown by ``old`` too, in the same order."""
    rest = iter(_words(old))
    return all(any(w == seen for seen in rest) for w in _words(new))


# ------------------------------------------------------------------------------------------------------------ the sentence


def test_a_sentence_reads_as_the_f_string_did_and_knows_where_its_values_are():
    folder, n, size = "/home/someone/Backups", 1234567, 2.345
    got = said("no room in {folder!r}: {n:,} rows, {size:.1f} GB {{sic}}, {nothing}", folder=folder, n=n, size=size, nothing=None)
    assert got == f"no room in {folder!r}: {n:,} rows, {size:.1f} GB {{sic}}, {None}"
    assert isinstance(got, str) and type(got) is Sentence
    # the folder is the one value: a figure and None are the app's own
    assert [got[a:b] for a, b in got.values] == [repr(folder)]


@pytest.mark.parametrize("value", ["write", "42", "", "a b", 3 + 4j, Path("x/y"), b"bytes", ["a"], {"k": 1}])
def test_everything_but_a_figure_is_a_value_whatever_it_holds(value):
    got = said("[{v}]", v=value)
    assert got == f"[{value}]"
    assert [got[a:b] for a, b in got.values] == ([f"{value}"] if f"{value}" else [])


@pytest.mark.parametrize("value", [7, 2.5, True, False, None, judged("No space left on device"), judged(12)])
def test_a_figure_none_and_a_judged_text_are_not_marked(value):
    assert said("[{v}]", v=value).values == ()


def test_a_sentence_inside_a_sentence_keeps_its_values_at_their_new_place():
    inner = said("could not open {name}", name="write")
    for outer in (said("the import failed ({why})", why=inner), said("the import failed ({why})", why=judged(inner))):
        assert outer == "the import failed (could not open write)"
        assert [outer[a:b] for a, b in outer.values] == ["write"]
    # asked for in another shape (repr, a width), the inner text is one value whole
    shaped = said("{why!r}", why=inner)
    assert [shaped[a:b] for a, b in shaped.values] == [repr(str(inner))]


def test_a_joined_list_keeps_each_items_values_and_a_plain_item_is_a_value_whole():
    items = [said("{name}: unsafe member name", name="write"), "articles (not a backup)", 7]
    got = joined("; ", items)
    assert got == "write: unsafe member name; articles (not a backup); 7"
    assert [got[a:b] for a, b in got.values] == ["write", "articles (not a backup)", "7"]
    assert masked(got, values=got.values) == "<x>: unsafe member name; <x>; <x>"
    # more items than a text may carry positions for: one value from the first to the last, never none
    many = joined(", ", ["write"] * 600)
    assert many.values == ((0, len(many)),) and masked(many, values=many.values) == "<x>"
    assert joined(", ", []) == "" and joined(", ", []).values == ()
    assert joined(", ", None).values == ((0, len(joined(", ", None))),)  # type: ignore[arg-type]  # not a list: never raises, all a value
    inside = said("These backups cannot be imported: {refused}. Nothing was started", refused=joined("; ", items[:1]))
    assert masked(inside, values=inside.values) == "These backups cannot be imported: <x>: unsafe member name. Nothing was started"


def test_the_unfinished_migrations_sentence_masks_the_safety_copys_path_whole():
    """The path stood unquoted in the sentence: with a space in a folder's name, what followed the space was read as words,
    and a folder named with app words was shown."""
    from src.database.country_form import unfinished_message

    path = "/srv/my backup write gate/articles copy.db"
    got = unfinished_message("running", path)
    assert got == unfinished_message("running", path) and path in got and "(state: running)" in got
    assert [got[a:b] for a, b in got.values] == [path]
    read_as_one_text = masked(str(got))
    assert {"backup", "write", "gate", "articles"} & set(_words(read_as_one_text.split("began at ")[1].split(" can be put back")[0]))
    shown = masked(got, values=got.values)
    assert "the run began at <x> can be put back" in shown and "(state: running)" in shown
    # handed on by the restore's refusal, which says the helper's sentence inside its own
    refusal = said("nothing was restored: {unfinished_message}", unfinished_message=judged(got))
    assert "the run began at <x> can be put back" in masked(refusal, values=refusal.values)
    assert unfinished_message("running").values == () and " at " not in unfinished_message("running").split("began")[1][:4]


def test_the_helpers_that_say_a_member_or_a_file_hand_it_over_as_a_value():
    from src.backup import bounded_hash
    from src.backup.volumes import member_in_use

    got = member_in_use("write articles.db")
    assert [got[a:b] for a, b in got.values] == ["write articles.db"]
    assert masked(got, values=got.values).startswith("another program is using the staged backup member <x> right now")

    with pytest.raises(bounded_hash.LongerThanListed) as caught:
        bounded_hash.sha256_read(_Sized(), max_bytes=3)
    recorded = record_text(caught.value, typed=False)
    assert recorded == _Sized.name and masked(recorded, values=sentence.spans_of(recorded) or ()) == "<x>"


class _Sized:
    """An open file larger than the size listed for it, as ``sha256_read`` sees one."""

    name = "/media/someone/write gate.vol"

    def __init__(self):
        import tempfile

        self._f = tempfile.TemporaryFile()  # noqa: SIM115 - closed with the object
        self._f.write(b"x" * 16)
        self._f.seek(0)

    def fileno(self):
        return self._f.fileno()

    def read(self, n):
        return self._f.read(n)


@pytest.mark.parametrize(
    "template, values",
    [("{missing}", {}), ("{a.b}", {"a": 1}), ("{a[0]}", {"a": [1]}), ("{", {}), ("}", {}), ("{a:{b}}", {"a": 1, "b": 2}), ("{0}", {})],
)
def test_a_sentence_that_cannot_be_written_never_raises_and_is_all_a_value(template, values):
    got = said(template, **values)
    assert got.values == ((0, len(got)),)
    assert masked(got, values=got.values) == vocab_mask.MASK


def test_a_text_made_from_a_sentence_is_a_plain_text_and_a_copy_is_a_sentence():
    s = said("the import of {named} failed", named="write")
    for made in (s[:10], s + "!", f"{s}", str(s), s.upper(), json.loads(json.dumps(s))):
        assert type(made) is str
    for same in (pickle.loads(pickle.dumps(s)), copy.deepcopy(s), copy.copy(s)):
        assert type(same) is Sentence and same == s and same.values == s.values
    # an exception raised with one survives a pickle (a pool's worker raises across a process)
    again = pickle.loads(pickle.dumps(ValueError(s)))
    assert again.args[0].values == s.values


@pytest.mark.parametrize(
    "values",
    [None, "12", 7, [[1]], [[1, 2, 3]], [["1", 2]], [[True, 2]], [[1.0, 2]], [[2, 1]], [[-5, 0]], [[90, 99]], [[0, 1]] * 300, {"a": 1}],
)
def test_positions_that_are_not_positions_are_not_used(values):
    assert sentence.checked_spans(values, 10) == ()
    assert masked("the import failed", values=values) == masked("the import failed")


def test_positions_are_sorted_merged_and_cut_to_the_text():
    assert sentence.checked_spans([[8, 20], [0, 2], [1, 4], [4, 5]], 10) == ((0, 5), (8, 10))


def test_an_exceptions_record_keeps_the_values_of_the_sentence_it_was_raised_with():
    exc = OSError(said("{path} is not a folder to restore from.", path="/media/someone/write"))
    assert str(exc) == "/media/someone/write is not a folder to restore from."
    for typed in (False, True):
        got = record_text(exc, typed=typed, limit=2000)
        assert got == ("OSError: " if typed else "") + str(exc)
        assert [got[a:b] for a, b in got.values] == ["/media/someone/write"]
    # cut through the sentence, it is a plain text again (the mask reads it as it always did)
    assert type(record_text(exc, typed=False, limit=12)) is str
    assert type(record_text(OSError("a plain message"), typed=False)) is str


# ---------------------------------------------------------------------------------------------------------------- the mask


@pytest.mark.parametrize("word", APP_WORDS_A_USER_CAN_TYPE)
def test_a_value_that_is_an_app_word_no_label_holds_is_masked(word):
    """The mask's stated limit before this row: with no label to compare against, the word passed as the app's."""
    assert word in vocab_mask.vocabulary()
    s = said("the import of {named} failed, so the shared working copy was discarded", named=word)
    assert masked(str(s)) == str(s)  # read as one text, the word passes
    assert masked(s, values=s.values) == "the import of <x> failed, so the shared working copy was discarded"


def test_only_the_value_is_masked_not_the_same_word_in_the_sentence():
    s = said("could not write {name} to the write gate", name="write")
    assert masked(s, values=s.values) == "could not <x> <x> to the write gate".replace("<x> <x>", "write <x>")


@pytest.mark.parametrize(
    "template, value, expected",
    [
        ("holder={v!r} busy", "oo-wiki-drain", "holder=<x> busy"),  # a thread's name handed over as a plain value is one
        ("pre-{v}-post gate", "write", "<x> gate"),  # a token that holds a value is masked whole
        ("gate timed {v}", "out", "gate <x>"),  # a fixed phrase a value is part of is not kept, none of it
        ("{v} denied gate", "Permission", "<x> gate"),
        ("rows {v}", "42", "rows <x>"),  # a figure handed over as text is a value
        ("a({v})b gate", "?!", "a(<x>)b gate"),  # punctuation of a value does not stay
        ("{v}", "write gate busy", "<x>"),
        ("gate {v} busy", "a\tb  c", "gate <x> busy"),
        ("the gate '{v}' busy", "write", "the gate <x> busy"),
        ("gate {v}", "x/y", "gate <x>"),
    ],
)
def test_what_stands_at_a_value_is_masked_whatever_it_is(template, value, expected):
    s = said(template, v=value)
    assert masked(s, values=s.values) == expected


def test_the_figures_and_a_judged_holder_are_read_as_before():
    s = said(row835.GATE.replace("{!r}", "{holder!r}"), holder=judged("oo-wiki-drain"))
    assert s.values == ()
    assert masked(s, values=s.values) == masked(str(s)) == str(s)


def test_a_label_whose_case_forms_differ_in_length_is_masked_when_it_is_handed_over_as_a_value():
    """Row 835's known limit is a limit of COMPARING a label with a text. A label handed over as a value is not compared."""
    label = row835.LONGER_WHEN_LOWERED + "stanbul write"
    for shown in (label, label.upper(), label.lower(), label.title(), label.casefold()):
        s = said("the import of {named} failed", named=shown)
        for deny in (frozenset(), private_words(label)):
            assert masked(s, values=s.values, deny=deny) == "the import of <x> failed"


def test_a_value_that_does_not_clean_apart_as_it_does_together_masks_the_whole_text():
    """A combining mark at the head of a value joins the letter before it when the text is normalised: the positions would
    then sit on other characters than the ones they were given for, so nothing is kept."""
    s = said("gate{v} busy", v="́x")
    assert vocab_mask.clean_marked(str(s), 2000, s.values) is None
    assert masked(s, values=s.values) == vocab_mask.MASK


def _representative_texts() -> list[str]:
    """Every string of the row 831 and row 835 tests (their hostile inputs, their journal lines, their probes), read from the
    modules and from their source."""
    found: set[str] = {"Errno " * 3000, '"' * 5000, row835.LONGER_WHEN_LOWERED * 50 + " interrupted", "x́y key=abc rest"}
    for module in (row831, row835):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        found.update(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
        found.update(v for v in vars(module).values() if isinstance(v, str))
    found.add(row835.GATE.format("import-queue"))
    return sorted(t for t in found if len(t) > 2)


_DENIES = (
    frozenset(),
    private_words("write gate family photos"),
    private_words("oo-wiki-drain interrupted Permission denied database"),
)
_VALUES = (
    "write", "family", "interrupted", "Permission denied", "oo-wiki-drain", "'", '"', "`", "key", "password hunter2",
    "/home/j/x.db", "a b c", "1234567", "12", "́", row835.LONGER_WHEN_LOWERED + "stanbul", "x@y.z",
    "database is locked", "", "timed", "out", "No such file", "ｐａｓｓ", "​", "a\x00b", "import-queue",
    "gate busy", "<x>", "<", "x>", "Errno", "28", "3.5", "?", "value=", "holder=",
)


def test_the_representative_set_is_the_hostile_one():
    texts = _representative_texts()
    assert len(texts) > 300
    assert row831.MESSAGE in texts and any("​" in t for t in texts) and any(len(t) > 10_000 for t in texts)


def test_a_text_with_no_values_is_written_exactly_as_before():
    """The unchanged path: no positions, an empty list and a list that is not one all give what ``masked(text)`` gives."""
    for text in _representative_texts():
        for deny in _DENIES:
            want = masked(text, deny=deny)
            assert masked(text, deny=deny, values=()) == want
            assert masked(text, deny=deny, values=[]) == want
            assert masked(text, deny=deny, values="not positions") == want
        assert masked(text, sql=True, values=()) == masked(text, sql=True)


def test_a_text_with_values_never_shows_a_word_the_same_text_shows_without_them():
    """The property that makes the row safe to ship: marking values only takes words away. Seeded: positions drawn at
    random in each text as it is, and values (hostile ones included) put into each text at random places by ``said``."""
    rng = random.Random(850)
    checked = masked_more = 0
    for text in _representative_texts():
        for _ in range(1 if len(text) > 4000 else 3):
            n = len(text)
            drawn = []
            for _ in range(rng.randint(1, 3)):
                a = rng.randint(0, n)
                drawn.append((a, min(n, a + rng.randint(0, 12))))
            at = sorted(rng.sample(range(n + 1), k=2))
            braced = [text[: at[0]], text[at[0]: at[1]], text[at[1]:]]
            braced = [p.replace("{", "{{").replace("}", "}}") for p in braced]
            s = said(braced[0] + "{a}" + braced[1] + "{b}" + braced[2], a=rng.choice(_VALUES), b=rng.choice(_VALUES))
            for txt, spans in ((text, drawn), (str(s), list(s.values))):
                for deny in _DENIES:
                    old = masked(txt, deny=deny)
                    new = masked(txt, deny=deny, values=spans)
                    assert _shows_no_more(new, old), (txt[:120], spans, old[:200], new[:200])
                    checked += 1
                    masked_more += new != old
    assert checked > 3000 and masked_more > 1000  # the positions were used, not ignored


def test_a_value_leaves_nothing_that_an_unknown_token_in_its_place_would_not():
    for value in (*APP_WORDS_A_USER_CAN_TYPE, "interrupted", "oo-wiki-drain", "Permission denied", "import-queue", "42x"):
        for template in ("the import of {v} failed", "holder={v!r} busy", "could not open {v}: Permission denied", "x {v}", "'{v}'"):
            s = said(template, v=value)
            unknown = masked(said(template, v=judged("zzyzxville")))
            assert _shows_no_more(masked(s, values=s.values), unknown), (template, value)


@pytest.mark.parametrize(
    "text",
    ["a" * 20000, "'" * 100000, "a " * 20000, ("x" * 50 + " ") * 2000, "Errno " * 20000, "timed out " * 10000,
     "Errno 'x' " * 10000, "1 2 " * 20000, "<x>" * 20000, "a/b " * 10000, "a.b-c_d " * 10000],
)
@pytest.mark.parametrize("spans", ["many", "one", "all"])
def test_the_work_with_values_is_bounded_by_the_length_read(text, spans):
    """Counted in calls, never on a clock (row 853's measure, ``_steps``): within the bound a text without values has, and
    four times the text read costs about four times the calls."""
    values = {"many": [[i * 31, i * 31 + 7] for i in range(sentence.MAX_VALUES)], "one": [[5, 9]], "all": [[0, 10**6]]}[spans]
    masked("warm", values=[[0, 1]])
    small = row831._steps(lambda: masked(text, limit=2000, values=values))
    assert small <= row831._STEPS_PER_CHAR * 4 * 2000, f"{small} calls for a field cut to {4 * 2000} characters"
    large = row831._steps(lambda: masked(text, limit=8000, values=values))
    assert large <= 6 * max(small, 1000), f"{small} calls at limit 2000, {large} at limit 8000"


#: The identifiers this row adds to the packages the vocabulary is read from. Each is a snake_case name made of words the
#: vocabulary already held, which the mask already wrote as itself (its rule for such names), and none starts with an
#: underscore: a name that does has an empty first part, was masked before, and would be shown once it is an identifier.
_IDENTIFIERS_OF_THIS_ROW = (
    "checked_spans", "clean_marked", "keys_with_values", "last_values", "marked_gap", "masked_text_marked", "max_values",
    "rj_last_line_values", "rj_values_dropped", "rj_values_keys", "rj_values_suffix", "sentence_with", "spans_of",
    "values_beside", "values_suffix", "dest_parent", "engine_url_get_backend_name", "gf_limit", "info_filename",
    "max_members", "mf_path", "mm_name", "p_name", "self_path_name", "src_p_name", "swap_settings_hold_s", "value_b",
    "window_mark",
)


def test_the_identifiers_this_row_adds_show_no_word_that_was_masked_before():
    vocab = vocab_mask.vocabulary()
    for word in _IDENTIFIERS_OF_THIS_ROW:
        assert word in vocab and not word.startswith("_")
        without = vocab - {word}
        for shape in ("{}", "backup {} failed", "x.{}", "{}-x", "'{}'", "{}/x"):
            text = shape.format(word)
            assert masked(text, vocab=vocab) == masked(text, vocab=without), text
    # and the new module defines no name of its own that starts with an underscore (its words would be new to the mask);
    # the three it has were identifiers of other modules before this row (read on the commit before: in its vocabulary)
    tree = ast.parse(Path(sentence.__file__).read_text(encoding="utf-8"))
    named = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.ClassDef)}
    named |= {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    assert {n for n in named if n.startswith("_")} == {"__init__", "__slots__", "_converted"}, named


# ------------------------------------------------------------------------------------------- the journal and what leaves


def _failed_import(label: str, value: str) -> tuple[str, str]:
    """One import journal written by the real writer, failed with a sentence that holds ``value``; its id and the message."""
    try:
        with runlog.run("import", label=label, dest="/srv/backups") as rl:
            raise RuntimeError(said("could not merge {named} into your corpus: {why}", named=value, why=judged("database is locked")))
    except RuntimeError as exc:
        return rl.run_id, str(exc)


def test_the_journal_on_disk_reads_as_before_with_the_positions_beside_the_text(journals):
    rid, message = _failed_import("holiday", "write")
    lines = [json.loads(ln) for ln in (journals / f"{rid}.jsonl").read_text(encoding="utf-8").splitlines()]
    error = next(ln for ln in lines if ln["ev"] == "error")
    assert error["msg"] == message == "could not merge write into your corpus: database is locked"
    assert [error["msg"][a:b] for a, b in error["msg_values"]] == ["write"]
    assert message in error["traceback"]
    # the user's own reading of the journal (the summary the Import window and the journal page show) has the text whole
    assert runlog.summarise(rid)["errors"][0]["msg"] == message


def test_the_archive_member_masks_the_value_in_the_message_the_summary_and_the_traceback(journals):
    rid, _message = _failed_import("holiday", "write")
    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    error = next(m for m in got["raw"][rid]["milestones"] if m["ev"] == "error")
    assert error["msg"] == "could not merge <x> into your corpus: database is locked"
    assert error["traceback"].splitlines()[-1] == "RuntimeError: could not merge <x> into your corpus: database is locked"
    detail = next(d for d in got["detail"] if d.get("run_id") == rid)
    assert detail["errors"][0]["msg"] == error["msg"]
    # the positions are used, never written
    assert b"_values" not in bundle._member_bytes(got)
    assert "msg_values" not in json.dumps(got)


def test_the_same_line_without_its_positions_is_read_as_before(journals):
    """What the mask did before this row, pinned on the same journal: the app word passes when nothing says it is a value."""
    rid, _message = _failed_import("holiday", "write")
    path = journals / f"{rid}.jsonl"
    lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]
    for ln in lines:
        ln.pop("msg_values", None)
    path.write_text("".join(json.dumps(ln) + "\n" for ln in lines), encoding="utf-8")
    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    error = next(m for m in got["raw"][rid]["milestones"] if m["ev"] == "error")
    assert error["msg"] == "could not merge write into your corpus: database is locked"


def test_a_discards_reason_keeps_its_values_apart(journals):
    rl = runlog.begin("import", label="holiday", dest="/srv/backups")
    assert rl is not None
    runlog.end("ok")
    reason = said("post-merge verification refused {named}, so the shared working copy could not be trusted", named="articles")
    assert runlog.mark_discarded(rl.run_id, why="verification-refused", reason=reason)
    line = json.loads((journals / f"{rl.run_id}.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["reason"] == str(reason) and [line["reason"][a:b] for a, b in line["reason_values"]] == ["articles"]
    got = json.loads(bundle._member_bytes(bundle._run_journal_member()))
    settled = next(m for m in got["raw"][rl.run_id]["milestones"] if m["ev"] == "settled_after_end")
    assert settled["reason"] == "post-merge verification refused <x>, so the shared working copy could not be trusted"
    assert "reason_values" not in settled


def test_the_field_data_file_carries_no_position_and_counts_what_it_counted_before(journals):
    rid, _message = _failed_import("holiday", "write")
    with_positions = build_run_journal()
    path = journals / f"{rid}.jsonl"
    lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]
    path.write_text("".join(json.dumps({k: v for k, v in ln.items() if k != "msg_values"}) + "\n" for ln in lines), encoding="utf-8")
    without = build_run_journal()
    assert "_values" not in json.dumps(with_positions)

    def comparable(payload):
        return json.dumps({k: v for k, v in payload.items() if k not in ("generated_at", "built_at", "t")}, sort_keys=True)

    assert comparable(with_positions) == comparable(without)


def test_positions_forged_in_a_journal_line_only_mask_more():
    line = {"ev": "error", "t": "2026-12-10T10:00:00Z", "cls": "MergeError", "msg": "write gate busy after 30.0s"}
    plain = run_journal_record_projected(dict(line), {})
    for forged in ([[0, 5]], [[6, 10], [0, 5]], [[0, 999]], "x", [[0, "5"]], None, 5, [[0, 5]] * 1000):
        got = run_journal_record_projected({**line, "msg_values": forged}, {})
        assert "msg_values" not in got
        assert _shows_no_more(got["msg"], plain["msg"])
    assert run_journal_record_projected({**line, "msg_values": [[0, 5]]}, {})["msg"] == "<x> gate busy after 30.0s"


_GARBAGE_POSITIONS = (
    "[[Infinity, 3]]", "[[0, Infinity]]", "[[-Infinity, NaN]]", "[[NaN, NaN]]", "[[1e400, 2]]", "[[0, 1e400]]",
    "[[" + "9" * 400 + ", " + "9" * 401 + "]]", "[[-" + "9" * 400 + ", 5]]", "[[[0, 5]]]", "[[[[]]]]", '{"a": [0, 5]}',
    '[{"0": 5}]', "[[0, 5, 9]]", "[0, 5]", "Infinity", "NaN", "1e400", '"0,5"', "true", "null", "[[true, 5]]", "[[0.0, 5.0]]",
    "[[null, null]]", '[["0", "5"]]', "[]", "[[]]", "[[5, 0]]", "[" + "[0, 1]," * 5000 + "[0, 1]]",
)


@pytest.mark.parametrize("garbage", _GARBAGE_POSITIONS)
@pytest.mark.parametrize("key", ["msg", "reason"])
def test_no_positions_json_can_hold_make_the_projection_raise_or_show_more(garbage, key):
    """A journal line is read from disk: ``json.loads`` accepts Infinity, NaN and a number of any size. The reader that
    carried a message's positions into its traceback's last line caught two classes and not ``OverflowError``, so one such
    line replaced the whole run-journal member by a failure note."""
    text = "write gate busy after 30.0s"
    traceback = json.dumps("Traceback (most recent call last):\nMergeError: " + text)
    line = json.loads(
        f'{{"ev": "error", "t": "2026-12-10T10:00:00Z", "cls": "MergeError", "{key}": {json.dumps(text)}, '
        f'"{key}_values": {garbage}, "traceback": {traceback}}}'
    )
    plain = run_journal_record_projected({k: v for k, v in line.items() if not k.endswith("_values")}, {})
    got = run_journal_record_projected(line, {})
    assert key + "_values" not in got
    assert _shows_no_more(got[key], plain[key]) and _shows_no_more(got["traceback"], plain["traceback"])
    raw = {"import-20261210T100000Z-abcd": {"milestones": [line], "beats": []}}
    assert "_values" not in json.dumps(run_journal_lines_projected(raw, {}))


@pytest.mark.parametrize("key", ["msg_values", "reason_values", "traceback_values", "sql_values", "unmeasured_values"])
@pytest.mark.parametrize("forged", [[[0, 5]], [[11, 4107]], 12345, "x", {"a": 1}, None])
def test_positions_with_no_text_beside_them_never_leave(key, forged):
    """Numbers pass the allow-list, so a forged ``msg_values`` on a line with no ``msg`` rode into the zip as numbers."""
    for line in ({"ev": "error", key: forged}, {"ev": "knobs", "workers": 4, key: forged}, {"nested": {"deeper": [{key: forged}]}}):
        counts: dict[str, int] = {}
        assert key not in json.dumps(run_journal_record_projected(line, counts))
        assert counts.get("keys", 0) == 0  # dropped, not counted as a withheld key: the file says what it said before


def test_the_write_gates_refusal_reads_as_before_and_still_names_its_holder():
    from src.database import writer

    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with writer.write_lock():
            held.set()
            done.wait(30)

    t = threading.Thread(target=hold, name="import-queue", daemon=True)
    t.start()
    try:
        assert held.wait(30)
        with pytest.raises(writer.WriteGateBusy) as caught, writer.write_lock(timeout=0.01):
            pass
    finally:
        done.set()
        t.join(30)
    text = str(caught.value)
    assert re.fullmatch(r"write gate busy after 0\.01s \(holder='import-queue', held_for_s=[0-9.]+, queued=\d+\)", text), text
    recorded = record_text(caught.value, typed=False)
    assert masked(recorded, values=sentence.spans_of(recorded) or ()) == text


# ------------------------------------------------------------------------------------------------ the writers stay converted

#: The calls that hand the run journal a free text, and where the text is: a keyword, or the first argument.
_JOURNAL_TEXTS = {"milestone": ("msg", "reason"), "mark_discarded": ("reason",), "_discard_group": (0,)}


def _is_text(n: ast.AST) -> bool:
    return isinstance(n, ast.JoinedStr) or (isinstance(n, ast.Constant) and isinstance(n.value, str))


def _is_interpolated(node: ast.AST, skip: frozenset[int] = frozenset()) -> bool:
    """Whether ``node`` builds a text by putting values into it: an f-string with a field, ``"..." % x``, ``.format(...)``,
    or a text joined with ``+`` to something that is not a literal (``"..." + ", ".join(names)``)."""
    for n in ast.walk(node):
        if id(n) in skip:
            continue
        if isinstance(n, ast.JoinedStr) and any(isinstance(v, ast.FormattedValue) for v in n.values):
            return True
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod) and _is_text(n.left):
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format":
            return True
        if (
            isinstance(n, ast.BinOp)
            and isinstance(n.op, ast.Add)
            and any(_is_text(x) for x in ast.walk(n))
            and not all(isinstance(x, ast.Constant | ast.BinOp | ast.Add) for x in ast.walk(n))
        ):
            return True
    return False


def _said_calls(tree: ast.AST) -> list[ast.Call]:
    return [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and (
            isinstance(n.func, ast.Attribute) and n.func.attr == "said"
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "sentence"
        )
    ]


def _inside_said(tree: ast.AST) -> frozenset[int]:
    """The nodes inside a ``sentence.said(...)`` or ``sentence.joined(...)`` call: what is built there is handed over as a value."""
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("said", "joined")
        and isinstance(n.func.value, ast.Name) and n.func.value.id == "sentence"
    ]
    return frozenset(id(x) for call in calls for x in ast.walk(call))


def _journal_text_findings(src: str, rel: str) -> list[str]:
    tree = ast.parse(src)
    skip = _inside_said(tree)
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = n.func.attr if isinstance(n.func, ast.Attribute) else (n.func.id if isinstance(n.func, ast.Name) else "")
        for where in _JOURNAL_TEXTS.get(name, ()):
            texts = [n.args[where]] if isinstance(where, int) and len(n.args) > where else [k.value for k in n.keywords if k.arg == where]
            out += [f"{rel}:{n.lineno} {name}() is handed an interpolated text" for t in texts if _is_interpolated(t, skip)]
    return out


def test_no_writer_hands_the_journal_an_interpolated_text():
    """A text handed to the journal with its values already in it is one the mask has to guess at. ``said(...)`` instead."""
    found = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if any(name in src for name in _JOURNAL_TEXTS):
            found += _journal_text_findings(src, path.relative_to(ROOT).as_posix())
    assert found == []


@pytest.mark.parametrize(
    "call",
    [
        'runlog.milestone("error", cls="X", msg=f"could not open {path}")',
        'runlog.milestone("error", msg="could not open %s" % path)',
        'mark_discarded(rid, why="w", reason="refused {}".format(label))',
        'self._discard_group(f"the import of {label} failed", why="w")',
        'self._discard_group("the import of " + f"{label}" + " failed")',
    ],
)
def test_the_reading_of_the_writers_finds_each_way_of_interpolating(call):
    assert _journal_text_findings(call, "x.py")
    said_instead = 'self._discard_group(sentence.said("the import of {label} failed ({n})", label=label, n=", ".join(f"{x}" for x in xs)))'
    assert _journal_text_findings(said_instead, "x.py") == []


_FIELD = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)(?:![rsa])?(?::[^{}]*)?\}")


def _said_findings(src: str, rel: str) -> tuple[int, list[str]]:
    tree = ast.parse(src)
    constants = {
        t.id: n.value.value
        for n in getattr(tree, "body", [])
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    calls = _said_calls(tree)
    out = []
    for call in calls:
        where = f"{rel}:{call.lineno}"
        first = call.args[0] if len(call.args) == 1 else None
        template = (
            first.value if isinstance(first, ast.Constant) and isinstance(first.value, str)
            else constants.get(first.id) if isinstance(first, ast.Name) else None
        )
        if template is None:
            out.append(f"{where} said() takes one template: a string literal, or a module constant that is one")
            continue
        if any(k.arg is None for k in call.keywords):
            out.append(f"{where} said() takes its values by name, never **")
            continue
        fields = {m.group(1) for m in _FIELD.finditer(template) if m.group(1)}
        if "{" in _FIELD.sub("", template) or "}" in _FIELD.sub("", template):
            out.append(f"{where} the template holds a brace that is not a plain field")
        if fields != {k.arg for k in call.keywords}:
            out.append(f"{where} fields {sorted(fields)} are not the values {sorted(k.arg or '' for k in call.keywords)}")
    return len(calls), out


def test_every_said_call_names_exactly_the_fields_of_a_fixed_template():
    """``said`` never raises (a template and values that do not fit become a text that is all a value), so a call that does
    not fit is found here, by reading it."""
    total, found = 0, []
    for path in sorted((ROOT / "src").rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if "sentence.said(" in src:
            n, bad = _said_findings(src, path.relative_to(ROOT).as_posix())
            total += n
            found += bad
    assert found == []
    assert total == 194  # 178 of them inside a raise (rows 1005, 1017 and 1018 added twelve, row 1031 two, row 1081 one, row 1023 two, row 1107 one, row 1073 one, row 1184 two, row 1195 three, row 1019 one, row 1021 six, row 1231 one, row 1331 one, row 1408 two, row 1505 one, row 1489 two, row 1678 one); the rest build a reason, a list's item or a helper's sentence


@pytest.mark.parametrize(
    "call",
    [
        'sentence.said(f"a {b}", b=b)',
        'sentence.said("a {b}")',
        'sentence.said("a {b}", b=b, c=c)',
        'sentence.said("a {b}", **values)',
        'sentence.said("a {b.c}", b=b)',
        'sentence.said(template, b=b)',
        'sentence.said("a {b}" + tail, b=b)',
    ],
)
def test_the_reading_of_said_calls_finds_each_misuse(call):
    assert _said_findings(call, "x.py")[1]
    assert _said_findings('T = "a {b!r} {c:,}"\nsentence.said(T, b=b, c=c)\nsentence.said("{{}} {d}", d=d)', "x.py") == (2, [])


#: The packages whose exceptions can end a journalled run, and so reach ``msg``.
_RAISING_PACKAGES = ("backup", "database", "ingest", "monitoring", "safety", "scheduler")
#: WHAT IS LEFT. The raise sites of those packages that still build their message by interpolation where this reading can
#: see it (``_interpolated_raises``: in the raise, or in a variable of the same scope), a file and its count. Zero slack
#: both ways FOR THAT READING: a new one fails here (say it with ``sentence.said``), and so does converting one without
#: lowering its count. ``src/backup`` and the two store modules an import raises from (``database/connect.py``,
#: ``database/writer.py``) hold none it can see; what it cannot see there is ``_HANDED_ON_RAISES`` below. The message of
#: each of these is still read by the mask as one text, as before row 850.
_INTERPOLATED_RAISES_LEFT = {
    "src/database/after_shutdown.py": 1,
    "src/database/country_form.py": 3,
    "src/database/derived_views.py": 1,
    "src/database/encrypt_tool.py": 1,
    "src/database/fts.py": 8,
    "src/database/library_generation.py": 1,
    "src/database/maintenance.py": 1,
    "src/database/pool_reserve.py": 1,
    "src/database/rebuild.py": 10,
    "src/database/repair.py": 9,
    "src/database/salvage.py": 9,
    "src/database/segment_open.py": 3,
    "src/database/source_identity.py": 3,
    "src/database/verify.py": 1,
    "src/ingest/__init__.py": 19,
    "src/ingest/airplane.py": 1,
    "src/ingest/egress_window.py": 2,
    "src/ingest/email.py": 3,
    "src/ingest/import_job.py": 1,
    "src/ingest/ipcc_spm.py": 10,
    "src/ingest/loopback_scope.py": 2,
    "src/ingest/sitemap.py": 3,
    "src/ingest/ssrf_guard.py": 2,
    "src/ingest/tor_throughput.py": 2,
    "src/monitoring/activity_ledger.py": 7,
    "src/monitoring/field_pieces.py": 2,
    "src/monitoring/keyword_write_cost.py": 1,
    "src/monitoring/p0_validation.py": 3,
    "src/monitoring/pinned_chromium.py": 2,
    "src/monitoring/release_run.py": 9,
    "src/monitoring/secret_scrub.py": 1,
    "src/monitoring/ui_walk_playwright.py": 2,
    "src/safety/crypto.py": 2,
    "src/safety/crypto_erase.py": 1,
    "src/safety/data_volume.py": 2,
    "src/safety/fetcher.py": 5,
    "src/safety/settings.py": 1,
    "src/scheduler/settings.py": 10,
}


def _interpolated_raises(src: str) -> int:
    """How many raise sites build their message by interpolation, in the raise itself or in a variable of the same scope
    handed to it (``m = f"..."; raise X(m)``; read loosely: any assignment to that name in the scope counts)."""
    tree = ast.parse(src)
    skip = _inside_said(tree)
    lines: set[int] = set()
    scopes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    for scope in (*scopes, tree):
        assigned: dict[str, list[ast.AST]] = {}
        for n in ast.walk(scope):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                assigned.setdefault(n.targets[0].id, []).append(n.value)
        for n in ast.walk(scope):
            if isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and (
                _is_interpolated(n.exc, skip)
                or any(
                    isinstance(a, ast.Name) and any(_is_interpolated(v, skip) for v in assigned.get(a.id, ()))
                    for a in n.exc.args
                )
            ):
                lines.add(n.lineno)
    return len(lines)


def _handed_on_raises(src: str) -> int:
    """How many raise sites are handed a message that is neither a literal nor a ``sentence.said(...)``: a helper's return,
    a constant's name, a variable, another exception's recorded words. The reading above cannot say what such a message
    holds."""
    tree = ast.parse(src)
    n_sites = 0
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and n.exc.args):
            continue
        first = n.exc.args[0]
        said_call = (
            isinstance(first, ast.Call) and isinstance(first.func, ast.Attribute) and first.func.attr == "said"
            and isinstance(first.func.value, ast.Name) and first.func.value.id == "sentence"
        )
        if not said_call and not _is_text(first) and not _is_interpolated(n.exc):
            n_sites += 1
    return n_sites


def test_the_raise_sites_left_unconverted_are_the_recorded_ones_to_the_count():
    now = {}
    for package in _RAISING_PACKAGES:
        for path in sorted((ROOT / "src" / package).rglob("*.py")):
            n = _interpolated_raises(path.read_text(encoding="utf-8"))
            if n:
                now[path.relative_to(ROOT).as_posix()] = n
    assert now == _INTERPOLATED_RAISES_LEFT
    assert sum(now.values()) == 145


#: WHAT THE READING ABOVE CANNOT SEE, in the converted files (``src/backup``, ``database/connect.py``,
#: ``database/writer.py``): the raise sites handed a message that is neither a literal nor ``sentence.said(...)``. A
#: constant's name, another exception's recorded words (``record_text(exc)``, which carries that exception's values), a
#: variable, or a helper's return. Two helpers say their sentence with ``said`` (``volumes.member_in_use``,
#: ``country_form.unfinished_message``); the others (``_barrier_refusal``, ``_swap_refusal``, ``_stopped_before_step``,
#: ``_no_key_opens``, ``_unread_of``, ``_not_regular``, the queue's refusal lines) are read by the mask as one text, as
#: before row 850. Pinned to the count so a new one is looked at.
_HANDED_ON_RAISES = {
    "src/backup/artifact.py": 2,
    "src/backup/country_codes.py": 5,  # row 1369: StagedSchemaRefused(_DEFINITION_UNKNOWN_KIND), a module constant
    "src/backup/country_migration.py": 1,
    "src/backup/export_job.py": 12,
    "src/backup/folder_backup.py": 10,  # row 1742: an OSError with fixed words; row 776: _TempCreateRefused(num) is handed the errno only; its sentence is fixed. Row 1489: folder_manifest_refusal, twice, a said sentence with a fixed reason
    "src/backup/import_queue.py": 5,  # row 1110: WaitStopped(a module constant) came; the start refuses a window-parking writer by name
    "src/backup/lane_merge.py": 3,  # row 1019: LaneMemberInUse / LaneMergeError(str(SharedOpenRefused)), one of its two fixed sentences
    "src/backup/merge.py": 19,  # rows 1046/1048: RestoreRefused(_ACTIVATION_UNRECORDED); row 1110: WaitStopped(STOPPED_WHILE_WAITING), constants; row 1654: MergeError(_DEFINITION_UNKNOWN_KIND), a module constant; row 1678: RestoreRefused(OPEN_ELSEWHERE_REFUSAL), three times, a module constant
    "src/backup/newsletter_export.py": 2,
    "src/backup/own_net.py": 6,  # row 1046: OSError(ELOOP, fixed words, the copy's own name), never a value; row 1497: NotADirectoryError the same way; row 1721: three OSErrors the same way
    "src/backup/runlog.py": 1,
    "src/backup/staged_key.py": 14,  # row 1500: a third _DEFINITION_ sentence; row 1019: StagedKeyError(NOT_PREPARED), a module constant; row 1185 added six: raise _unknown_collation(...) x3, StagedSchemaRefused(_SCHEMA_UNREAD), and the two _DEFINITION_ sentences
    "src/backup/unbuffered_read.py": 1,  # row 1031: OSError(err, fixed words): the Windows error number, never a path or value
    "src/backup/stream_backup.py": 5,
    "src/database/connect.py": 6,  # row 1721: an OSError with fixed words; row 1742: _not_regular's fixed words
}


def test_the_raise_sites_handed_a_message_built_elsewhere_are_the_recorded_ones():
    files = [*sorted((ROOT / "src" / "backup").glob("*.py")), ROOT / "src/database/connect.py", ROOT / "src/database/writer.py"]
    now = {p.relative_to(ROOT).as_posix(): _handed_on_raises(p.read_text(encoding="utf-8")) for p in files}
    assert {k: v for k, v in now.items() if v} == _HANDED_ON_RAISES


def test_the_reading_of_raise_sites_counts_each_way_and_not_a_said_one():
    assert _interpolated_raises('raise ValueError("no room for: " + ", ".join(names))') == 1
    assert _interpolated_raises('raise ValueError("no room" + " at all")') == 0
    assert _interpolated_raises('def f(p):\n    m = f"{p} is not a folder"\n    raise ValueError(m)') == 1
    assert _interpolated_raises('def f(p):\n    m = "is not a folder"\n    raise ValueError(m)') == 0
    assert _interpolated_raises('raise ValueError(sentence.said("{n}", n=sentence.joined("; ", [f"{x}" for x in xs])))') == 0
    # what it does not see, counted apart (_handed_on_raises): a helper's return and a bare variable
    assert _interpolated_raises('raise ValueError(member_in_use(name))') == 0 and _handed_on_raises('raise ValueError(member_in_use(name))') == 1
    assert _interpolated_raises('raise FileNotFoundError(filename)') == 0 and _handed_on_raises('raise FileNotFoundError(filename)') == 1
    assert _handed_on_raises('raise ValueError(sentence.said("{p}", p=p))') == 0 and _handed_on_raises('raise ValueError("x")') == 0
    assert _interpolated_raises('raise ValueError(f"{p} is not a folder")') == 1
    assert _interpolated_raises('raise ValueError("%s is not a folder" % p)') == 1
    assert _interpolated_raises('raise ValueError(T.format(p=p))') == 1
    assert _interpolated_raises('raise ValueError("is not a folder")') == 0
    assert _interpolated_raises('raise ValueError(sentence.said("{p} holds {n}", p=p, n=", ".join(f"{x}" for x in xs)))') == 0
