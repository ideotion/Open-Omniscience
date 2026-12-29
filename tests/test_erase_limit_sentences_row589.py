"""Row 589 (closing check; the defect itself was fixed as row 622): what the erase's limit text says once the holder check has run.

Row 589 asked that ``finish_holder_check`` keep every earlier sentence of ``report["limit"]`` when it adds the holder sentence
(the at-rest record, a sign-in token, the "not complete (count: N)" sentences, the shared-folder sentences). Row 622 fixed that by
rebuilding the limit from ``report["limit_detail"]``. This file pins, on that design:

1. the sentences row 589 names, whole and in their order, for both holder states, on a real erase and on the report alone;
2. what a SECOND holder check on the same report does (the detail is gone by then), and that no caller in ``src`` runs two;
3. what a drive that went away during the erase says, with a partly rewritten file, with and without a holder.

Sections 2 and 3 pin today's behaviour, including two places where the limit says less than the report's own fields (each is
marked "PINNED, NOT ENDORSED"): a change there is a wording decision, and the test that pins it is to be changed with it.
Runs on every platform: the holder probe is stood in for.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path

import pytest

from src import paths
from src.safety import crypto_erase as ce
from src.safety import data_volume
from tests.js_source_helper import python_function_source

HOLDER_STATES = [ce.HOLDER_HELD, ce.HOLDER_UNKNOWN]
_TAIL = "A byte-overwrite pass does NOT guarantee"
_SRC = Path(__file__).resolve().parents[1] / "src"

_RECORD = ce._RECORD_LEFT_SENTENCE
_TOKEN = ce._HF_TOKEN_LEFT_SENTENCE.format(folders="models/huggingface")
_SHAPED = ce._SHAPED_LEFT_SENTENCE.format(folders="cache", n=1)
_LINKED = ce._LINKED_LEFT_SENTENCE.format(n=2)
_SEGMENTS = ce._SEGMENTS_SHORT_SENTENCE.format(n=1)
_COPIES = ce._COPIES_SHORT_SENTENCE.format(n=3)


def _force_holder(monkeypatch, state: str) -> None:
    monkeypatch.setattr(ce, "shut_out_held", lambda generation: None)
    monkeypatch.setattr(ce, "settle_other_holders", lambda generation, **k: state)


def _closing(report: dict) -> str:
    """The closing note the holder check puts in place of the erase's own, as ``finish_holder_check`` builds it."""
    state = ce._guarantee_state(report)
    return ce._LIMIT_NOTE_NOT_CLEAN if state is True else ce._NOT_CLEAN_PLAIN_SENTENCE + " " + ce._clean_note(state)


# -- 1. the sentences row 589 names survive the holder check ---------------------------------------------------------------------


@pytest.mark.parametrize("state", HOLDER_STATES)
@pytest.mark.parametrize("encrypted", [True, False, None])
def test_the_named_sentences_are_all_kept_in_the_erase_s_own_order(monkeypatch, state, encrypted):
    """The whole text, not one sentence at a time: record, the counts, the rewrite sentences, the token, the folder sentences,
    then the holder's closing note. Nothing between them, nothing twice, never the clean guarantee."""
    pre = _RECORD + " " + _COPIES + " " + _SEGMENTS + " "
    post = ce._KEYS_LEFT_SENTENCE + " " + _TOKEN + " " + _LINKED + " " + _SHAPED + " " + ce._NOT_REMOVED_SENTENCE + " "
    report = {"limit_detail": [pre, post], "encrypted_corpus": encrypted, "partially_overwritten": 1, "not_overwritten": 1,
              "limit": pre + ce._PARTIAL_SENTENCE + " " + ce._FAILED_SENTENCE + " " + post + ce._clean_note(encrypted)}
    _force_holder(monkeypatch, state)
    assert ce.finish_holder_check(report, 0) == state
    assert report["limit"] == pre + ce._PARTIAL_SENTENCE + " " + ce._FAILED_SENTENCE + " " + post + _closing(report)
    assert ce._LIMIT_NOTE not in report["limit"] and "nothing in the erased library can be read" not in report["limit"]
    assert report["limit"].count(_TAIL) == 1


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_the_holder_sentence_comes_after_the_earlier_ones_never_in_their_place(monkeypatch, state):
    """Row 589 said "prepend"; main's design (row 622) says the earlier sentences first and lets only the closing note give way.
    Pinned as built: every earlier sentence is before the holder sentence."""
    report = {"limit_detail": [_RECORD + " ", _TOKEN + " "], "encrypted_corpus": True, "limit": "x"}
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    limit = report["limit"]
    assert limit.index(_RECORD) < limit.index(_TOKEN) < limit.index(ce._LIMIT_NOTE_NOT_CLEAN)
    assert limit.endswith(ce._LIMIT_NOTE_NOT_CLEAN)


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_real_erase_of_a_shared_folder_keeps_record_token_count_and_folder_sentences(tmp_path, monkeypatch, state):
    """A real erase, in a folder the app does not own, whose at-rest record could not be removed and whose Hugging Face home
    holds a token the erase left: the four kinds of sentence row 589 names are all in the limit after the holder check, each once,
    and the limit is exactly what the erase said before the check with the closing note changed."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    (tmp_path / "holiday.jpg").write_bytes(b"jpeg")
    (tmp_path / ce._MAIN_DB).write_bytes(os.urandom(8192))
    (tmp_path / "models" / "huggingface" / "hub").mkdir(parents=True)
    (tmp_path / "models" / "huggingface" / "modules").mkdir()
    (tmp_path / "models" / "huggingface" / "token").write_bytes(b"theirs?")
    (tmp_path / "cache" / "triton").mkdir(parents=True)
    (tmp_path / "cache" / "triton" / "kernel.bin").write_bytes(b"K")
    monkeypatch.setattr(ce, "_take_record", lambda folder, dfd=None: (None, "left"))
    _force_holder(monkeypatch, state)
    before: dict = {}
    real = ce.finish_holder_check

    def snap(report, generation):
        before["limit"], before["detail"] = report["limit"], list(report["limit_detail"])
        return real(report, generation)

    monkeypatch.setattr(ce, "finish_holder_check", snap)
    report = ce.quick_crypto_erase(confirm=True, data_dir=tmp_path)
    assert report["scope"] == "app-only" and report["other_holder"] == state, report
    assert report["at_rest_record"] == "left" and report["hf_token_left"] and report["shaped_left"], report
    limit = report["limit"]
    token = ce._HF_TOKEN_LEFT_SENTENCE.format(folders=", ".join(report["hf_token_left"]))
    shaped = [s for s in before["detail"][1].split(". ") if "the erase of the data folder is not complete (count: " in s]
    assert len(shaped) == 1, before["detail"]
    for sentence in (_RECORD, token, shaped[0]):
        assert limit.count(sentence) == 1, sentence
    assert limit.index(_RECORD) < limit.index(token) < limit.index(shaped[0]) < limit.index(_closing(report))
    # the whole of what the erase said before the check is still said, in the same order; only the closing note changed
    kept = before["detail"][0] + ce._incomplete_sentences(report) + before["detail"][1]
    assert kept.strip() and before["limit"].startswith(kept)
    assert limit == kept + _closing(report)
    assert str(tmp_path) not in limit, "no path of the operator's in the limit"


@pytest.mark.skipif(os.name != "posix", reason="a second name made with os.link (POSIX here; NTFS too, but the walk differs)")
@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_real_erase_with_a_holder_keeps_what_it_said_about_a_linked_file(tmp_path, monkeypatch, state):
    """From the lane's file, on main's design: the sentence is kept and said once; it comes BEFORE the holder's note (the lane's
    design put the note first, which is the only reason its own test fails on main)."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "settings.json").write_text("{}", encoding="utf-8")
    os.link(data / "settings.json", tmp_path / "other-name")
    _force_holder(monkeypatch, state)
    report = ce.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["other_holder"] == state
    linked = ce._LINKED_LEFT_SENTENCE.format(n=1)
    assert report["limit"] == linked + " " + _closing(report), report["limit"]
    assert report["limit"].count(_TAIL) == 1 and str(tmp_path) not in report["limit"]


def test_with_no_holder_seen_the_limit_is_left_exactly_as_the_erase_wrote_it(monkeypatch):
    report = {"limit_detail": [_RECORD + " ", _TOKEN + " "], "encrypted_corpus": True,
              "limit": _RECORD + " " + _TOKEN + " " + ce._DEFENCE_TAIL.lstrip()}
    said = report["limit"]
    _force_holder(monkeypatch, ce.HOLDER_NONE)
    assert ce.finish_holder_check(report, 0) == ce.HOLDER_NONE
    assert report["limit"] == said and "limit_detail" not in report


# -- 2. a second holder check on the same report ---------------------------------------------------------------------------------


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and (getattr(n.func, "id", None) == name or getattr(n.func, "attr", None) == name)]


def _enclosing(tree: ast.AST, call: ast.Call) -> str:
    owner = ""
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(n is call for n in ast.walk(fn)):
            owner = fn.name  # the innermost one is walked last
    return owner


def _sites(name: str) -> list[tuple[str, str, ast.Call]]:
    out = []
    for path in sorted(_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if name not in text:
            continue
        tree = ast.parse(text)
        out.extend((path.relative_to(_SRC).as_posix(), _enclosing(tree, c), c) for c in _calls(tree, name))
    return out


def test_no_caller_in_src_runs_the_holder_check_twice_on_one_report():
    """The proof by reading, held as a test: the check has two call sites, the erase's own (taken only when ``settle or own``) and
    the panic wipe's; the only caller of the erase is the panic wipe, which passes ``hold_for_rescrub=True`` (so ``own`` is False)
    and ``settle=False``, so the erase's own site is not taken on that route. Each report therefore gets exactly one check. A new
    call site fails here: it must be shown not to make a second check on a report (section 2 below says what one does)."""
    checks = sorted((f, fn) for f, fn, _c in _sites("finish_holder_check"))
    assert checks == [("safety/crypto_erase.py", "quick_crypto_erase"), ("safety/panic.py", "panic_wipe")], checks
    erases = _sites("quick_crypto_erase")
    assert [(f, fn) for f, fn, _c in erases] == [("safety/panic.py", "panic_wipe")], erases
    kw = {k.arg: getattr(k.value, "value", None) for k in erases[0][2].keywords}
    assert kw.get("hold_for_rescrub") is True and kw.get("settle") is False, kw
    text = (_SRC / "safety" / "crypto_erase.py").read_text(encoding="utf-8")
    body = python_function_source(text, "quick_crypto_erase")
    assert "own = not hold_for_rescrub" in body
    assert body.count("finish_holder_check(report, generation)") == 1
    assert "            if settle or own:\n                finish_holder_check(report, generation)" in body
    # no other name for it: nothing in src reaches the function by a string or an alias
    for path in sorted(_SRC.rglob("*.py")):
        t = path.read_text(encoding="utf-8")
        if "finish_holder_check" in t:
            assert path.relative_to(_SRC).as_posix() in ("safety/crypto_erase.py", "safety/panic.py"), path.name


@pytest.mark.parametrize("held, settle, expected", [(False, True, 1), (False, False, 1), (True, True, 1), (True, False, 0)])
def test_the_erase_runs_its_own_check_once_or_leaves_it_to_the_caller(tmp_path, monkeypatch, held, settle, expected):
    """The four ways the erase can be asked: it runs the check itself exactly once, or (the panic wipe's way: descriptors kept for
    the caller, ``settle=False``) not at all, and then the report still carries ``limit_detail`` for the caller's one check."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / ce._MAIN_DB).write_bytes(os.urandom(8192))
    _force_holder(monkeypatch, ce.HOLDER_HELD)
    ran: list[int] = []
    real = ce.finish_holder_check
    monkeypatch.setattr(ce, "finish_holder_check", lambda report, generation: ran.append(1) or real(report, generation))
    generation = ce.new_hold_generation() if held else None
    try:
        report = ce.quick_crypto_erase(confirm=True, data_dir=data, hold_for_rescrub=held, hold_generation=generation,
                                       settle=settle)
        assert len(ran) == expected
        assert ("limit_detail" in report) is (expected == 0)
        assert ("other_holder" in report) is (expected == 1)
    finally:
        if held:
            ce.rescrub_held(close=True, generation=generation, settle=False)


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_second_check_today_rebuilds_the_limit_without_the_earlier_sentences(monkeypatch, state):
    """PINNED, NOT ENDORSED. The first check takes ``limit_detail`` off the report, so a second one on the same report rebuilds
    the limit from nothing: the record, token and folder sentences are gone, and so is a sentence ``settle_removed`` put in front
    in between. Only what the report's counts carry (the two rewrite sentences, unlisted folders) and the holder's closing note
    are left. No caller in src does this (the test above). If a second check ever becomes reachable, this is the behaviour to
    change first, and this test with it."""
    report = {"limit_detail": [_RECORD + " ", ce._KEYS_LEFT_SENTENCE + " " + _TOKEN + " "], "encrypted_corpus": True,
              "limit": "x", "partially_overwritten": 1, "unlisted_folders": 1}
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    once = report["limit"]
    assert once == (_RECORD + " " + ce._PARTIAL_SENTENCE + " " + ce._KEYS_LEFT_SENTENCE + " " + _TOKEN + " "
                    + ce._LIMIT_NOTE_NOT_CLEAN + " " + ce._UNLISTED_SENTENCE)
    report["limit"] = ce._NOT_REMOVED_SENTENCE + " " + once  # as settle_removed does, after the check
    ce.finish_holder_check(report, 0)
    twice = report["limit"]
    assert twice == ce._PARTIAL_SENTENCE + " " + ce._LIMIT_NOTE_NOT_CLEAN + " " + ce._UNLISTED_SENTENCE
    for dropped in (_RECORD, ce._KEYS_LEFT_SENTENCE, _TOKEN, ce._NOT_REMOVED_SENTENCE):
        assert dropped not in twice, "today a second check drops this sentence"
    # what a second check never does: say a sentence twice, bring the clean guarantee back, or count a file twice
    assert twice.count(_TAIL) == 1 and twice.count(ce._PARTIAL_SENTENCE) == 1 and ce._LIMIT_NOTE not in twice
    assert report["partially_overwritten"] == 1 and report["other_holder"] == state


def test_a_second_check_that_sees_no_holder_changes_nothing(monkeypatch):
    """A second check whose answer is "none" leaves the limit alone (and so cannot bring the clean guarantee back), but it does
    overwrite ``other_holder`` with "none": the state of the first check is lost. Pinned; not reachable from src."""
    report = {"limit_detail": [_RECORD + " ", ""], "encrypted_corpus": True, "limit": "x"}
    _force_holder(monkeypatch, ce.HOLDER_HELD)
    ce.finish_holder_check(report, 0)
    once = report["limit"]
    _force_holder(monkeypatch, ce.HOLDER_NONE)
    assert ce.finish_holder_check(report, 0) == ce.HOLDER_NONE
    assert report["limit"] == once == _RECORD + " " + ce._LIMIT_NOTE_NOT_CLEAN
    assert report["other_holder"] == ce.HOLDER_NONE


# -- 3. a drive that went away during the erase ----------------------------------------------------------------------------------


@pytest.fixture
def lost_drive(tmp_path, monkeypatch):
    """A data folder on a marked drive that goes away while the erase runs, and a main database kept OUTSIDE it, on the internal
    disk, whose at-rest record the erase cannot remove. Returns (data folder, the folder of the outside store)."""
    data = tmp_path / "drive" / "OOS data"
    inside = tmp_path / "internal"
    inside.mkdir()
    marker = "a1b2c3d4e5f60718"
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setenv(data_volume.ENV_ID, marker)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("OO_COLUMNAR_DIR", raising=False)
    monkeypatch.setattr(paths, "_memo", None)
    monkeypatch.setattr("src.database.session.DATABASE_URL", "sqlite:///" + str(inside / "store.db"))
    (inside / "store.db").write_bytes(os.urandom(8192))
    for p, b in {data / "keys" / "custody_ed25519.pem": b"PRIVATE", data / "wiki_dumps" / "dump.xml.bz2": b"x" * 100}.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
    (data / data_volume.MARKER_NAME).write_text(json.dumps({"id": marker}), encoding="utf-8")
    monkeypatch.setattr(data_volume, "forget_volume_id", lambda *a, **k: None)
    monkeypatch.setattr(ce, "_drive_lost", lambda anchor: anchor is not None)
    real = ce._take_record
    monkeypatch.setattr(ce, "_take_record",
                        lambda folder, dfd=None: (None, "left") if Path(folder) == inside else real(folder, dfd))
    yield data, inside
    from src.database import drive_pin

    drive_pin._reset_for_tests()


def _erase_lost(data: Path) -> dict:
    ce._latch(data)  # as the panic does first (R802)
    return ce.quick_crypto_erase(confirm=True)


def test_an_erase_records_where_the_library_file_was(lost_drive, monkeypatch):
    """Row 1627: the free-space overwrite after it writes on the data folder's drive only, and must know that the library was not there."""
    data, inside = lost_drive
    monkeypatch.setattr(ce, "_LIBRARY_PLACE", None)
    where = (os.path.realpath(inside / "store.db"), (inside / "store.db").stat().st_dev)
    _erase_lost(data)
    assert where == ce._LIBRARY_PLACE


@pytest.mark.skipif(os.name == "nt", reason="on Windows no erase rules another holder out (the state is never none): the next test is its shape there")
def test_a_lost_drive_with_no_holder_says_the_drive_sentence_and_the_tail_only(lost_drive, monkeypatch):
    """PINNED, NOT ENDORSED, docket row 773 (R809's own limit, before any holder check): for a drive that went away the limit is the drive's
    sentences and the defence tail, and nothing else. Here the at-rest record of a store OUTSIDE the drive was left: the report's
    field says so, the limit does not ("key material may remain" is absent)."""
    data, _inside = lost_drive
    _force_holder(monkeypatch, ce.HOLDER_NONE)
    report = _erase_lost(data)
    assert report["drive_lost"] is True and report["other_holder"] == ce.HOLDER_NONE, report
    assert report["at_rest_record"] == "left", report
    assert report["limit"] == ce._drive_failure_sentence(report) + ce._DEFENCE_TAIL
    assert report["limit"].startswith(ce._DRIVE_LOST_SENTENCE)
    assert ce._RECORD_LEFT_SENTENCE not in report["limit"], "today the lost-drive limit does not carry this sentence"
    assert "nothing in the erased library can be read" not in report["limit"] and report["removed"] is False


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_lost_drive_with_a_holder_says_the_drive_sentence_then_the_holder_note(lost_drive, monkeypatch, state):
    """PINNED, NOT ENDORSED, docket row 773: the same erase with another holder not ruled out (every erase on Windows). The drive's sentences
    stay first, the holder's closing note follows, and the record sentence is still absent, as it was before the check: the
    holder check neither adds nor removes anything the erase's own lost-drive limit said, apart from the closing note."""
    data, _inside = lost_drive
    _force_holder(monkeypatch, state)
    report = _erase_lost(data)
    assert report["drive_lost"] is True and report["other_holder"] == state and report["at_rest_record"] == "left", report
    assert report["limit"] == ce._drive_failure_sentence(report) + " " + _closing(report)
    assert ce._RECORD_LEFT_SENTENCE not in report["limit"]
    assert report["limit"].count(_TAIL) == 1 and "nothing in the erased library can be read" not in report["limit"]
    assert "limit_detail" not in report


@pytest.mark.parametrize("state", HOLDER_STATES)
@pytest.mark.parametrize("forgotten, key", [(False, False), (True, False), (True, True)])
def test_a_lost_drive_with_a_partly_rewritten_file_and_a_holder(monkeypatch, state, forgotten, key):
    """The sentences and their order: the drive's (with "no longer remembers" and "key stays in memory" when they apply), then
    "only partially overwritten", then "could not be overwritten", then the holder's closing note. The partial sentence is said
    once and the defence tail once (the lane's two concerns). The sentences of ``limit_detail`` are not said (pinned above)."""
    report = {"drive_lost": True, "drive_forgotten": forgotten, "drive_key_in_memory": key, "encrypted_corpus": True,
              "partially_overwritten": 1, "not_overwritten": 1,
              "limit_detail": [_RECORD + " ", ce._KEYS_LEFT_SENTENCE + " "]}
    drive = ce._drive_failure_sentence(report)
    report["limit"] = drive + ce._DEFENCE_TAIL  # the erase's own lost-drive limit
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    limit = report["limit"]
    assert limit == drive + " " + ce._PARTIAL_SENTENCE + " " + ce._FAILED_SENTENCE + " " + ce._LIMIT_NOTE_NOT_CLEAN
    assert drive.startswith(ce._DRIVE_LOST_SENTENCE)
    assert (ce._DRIVE_FORGOTTEN_SENTENCE in limit) is forgotten and (ce._DRIVE_KEY_IN_MEMORY_SENTENCE in limit) is key
    assert limit.count(ce._PARTIAL_SENTENCE) == 1 and limit.count(_TAIL) == 1 and limit.count(ce._DRIVE_LOST_SENTENCE) == 1
    assert _RECORD not in limit and ce._KEYS_LEFT_SENTENCE not in limit, "today: not said beside a lost drive"


@pytest.mark.parametrize("encrypted", [False, None])
def test_a_lost_drive_with_a_partial_file_and_a_holder_on_a_store_not_known_encrypted(monkeypatch, encrypted):
    report = {"drive_lost": True, "encrypted_corpus": encrypted, "partially_overwritten": 2, "limit_detail": ["", ""]}
    drive = ce._drive_failure_sentence(report)
    report["limit"] = drive + ce._DEFENCE_TAIL
    _force_holder(monkeypatch, ce.HOLDER_UNKNOWN)
    ce.finish_holder_check(report, 0)
    assert report["limit"] == (drive + " " + ce._PARTIAL_SENTENCE + " " + ce._NOT_CLEAN_PLAIN_SENTENCE + " "
                               + ce._plain_sentence(encrypted) + ce._DEFENCE_TAIL)
    assert report["limit"].count(_TAIL) == 1


def test_a_lost_drive_with_a_partial_file_in_the_erase_s_own_pass_and_no_holder(monkeypatch):
    """PINNED, NOT ENDORSED, docket row 773: with no holder seen the limit stays as the erase wrote it for a lost drive, and that text has no
    "only partially overwritten" sentence for a file the erase's own pass stopped short on: the count is in the report (the CLI
    and the page say it from the count), the limit does not say it. With a holder (the test above) the same count IS said in the
    limit. The drive's sentence covers it in substance ("only partially erased ... could not be checked")."""
    report = {"drive_lost": True, "encrypted_corpus": True, "partially_overwritten": 1, "limit_detail": ["", ""]}
    report["limit"] = ce._drive_failure_sentence(report) + ce._DEFENCE_TAIL
    said = report["limit"]
    _force_holder(monkeypatch, ce.HOLDER_NONE)
    ce.finish_holder_check(report, 0)
    assert report["limit"] == said and ce._PARTIAL_SENTENCE not in said


class _ShutilSeenByTheErase:
    """``shutil`` as the erase module sees it, with ``disk_usage`` failing; every other name is the real one's."""

    @staticmethod
    def disk_usage(path):
        raise OSError(5, "no")

    def __getattr__(self, name):
        import shutil
        return getattr(shutil, name)


def test_a_lost_drive_with_a_late_partial_rewrite_and_no_holder_says_it_after_the_tail(tmp_path, monkeypatch):
    """The one case where the partial sentence reaches a lost drive's limit with no holder: a kept descriptor whose late rewrite
    stopped short (row 332). It is put after the drive's sentence and the tail (R809: the drive's sentence first), once."""
    blob = tmp_path / "seg-1.db"
    blob.write_bytes(b"B" * (2 * 1024 * 1024))
    monkeypatch.setattr(ce, "_fd_free_bytes", lambda fd: 0)
    # the module's own view of shutil only: ``ce.shutil`` IS the process's shutil, so replacing an attribute on it would reach every other user
    monkeypatch.setattr(ce, "shutil", _ShutilSeenByTheErase())
    fd = os.open(blob, os.O_RDWR | getattr(os, "O_BINARY", 0))
    generation = ce.new_hold_generation()
    with ce._HELD_LOCK:
        ce._HELD[generation] = [(fd, "whole", 4 * 1024 * 1024)]
        ce._WHOLE_HEADS[generation] = {fd}
    report = {"drive_lost": True, "encrypted_corpus": True, "partially_overwritten": 0, "partial_bytes_done": 0,
              "partial_bytes_known": 0, "not_overwritten": 0, "limit_detail": ["", ""]}
    drive = ce._drive_failure_sentence(report)
    report["limit"] = drive + ce._DEFENCE_TAIL
    try:
        state = ce.finish_holder_check(report, generation)
        ce.finish_holder_check(report, generation)  # a second check says and counts the file once
    finally:
        ce.rescrub_held(close=True, generation=generation, settle=False)
    if state != ce.HOLDER_NONE:
        pytest.skip("the held file's own state made the check answer other than none on this platform")
    assert report["partially_overwritten"] == 1, report
    assert report["limit"] == drive + ce._DEFENCE_TAIL + " " + ce._PARTIAL_SENTENCE


def test_a_drive_not_there_keeps_its_sentence_alone_whatever_the_holder(monkeypatch):
    report = {"drive_absent": True, "encrypted_corpus": True, "partially_overwritten": 1,
              "limit_detail": [_RECORD + " ", ""], "limit": ce._DRIVE_ABSENT_SENTENCE}
    _force_holder(monkeypatch, ce.HOLDER_HELD)
    assert ce.finish_holder_check(report, 0) == ce.HOLDER_HELD
    assert report["limit"] == ce._DRIVE_ABSENT_SENTENCE


# -- the row's grep: every place that assigns report["limit"] --------------------------------------------------------------------


def test_every_assignment_to_the_limit_in_the_erase_module_is_one_of_the_known_ones():
    """Row 589: "grep the module for any other assignment that replaces report["limit"]". Held as a test: ten assignments, in three
    functions, and only one of them (the holder check's) builds the text anew; it builds it from ``limit_detail`` and the counts.
    The others put a sentence in front of, or after, the text already there, or stand in for a missing or clean text."""
    tree = ast.parse((_SRC / "safety" / "crypto_erase.py").read_text(encoding="utf-8"))
    found: dict[str, int] = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AugAssign) else []
            for t in targets:
                if (isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value == "limit"
                        and getattr(t.value, "id", None) == "report"):
                    found[fn.name] = found.get(fn.name, 0) + 1
    assert found == {"settle_removed": 6, "_fold_held_shorts": 3, "finish_holder_check": 1}, found
