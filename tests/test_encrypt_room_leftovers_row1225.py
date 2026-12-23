"""Rows 1225 and 1226: a room refusal names the room an earlier encryption's leftover copies take, and the page reads every
sentence of a refusal at start back into its parts.

Row 1225: an encryption stopped part way (at a start, or by the operator's button) can leave its copies beside the store: the
plaintext snapshot ``pre-encrypt-<time>-<name>``, the unfinished encrypted copy ``<name>.enc-<time>`` and the replaced file's
second name ``<name>.replaced-<time>``. They take room on the same drive, so the next room check could refuse without saying
why the drive is full. What is pinned here:

* the refusal says how much of the drive those copies take and where each kind goes, in a sentence of its own after the room
  sentence: unfinished encrypted copies under Import, Safety copies (the list that shows them), the plaintext snapshots from the
  folder that holds the store, by hand (no list in the app offers them); neither is called "encrypted", which only a header read
  may say (R1039), and a file with a second name is not counted (deleting one name frees nothing); a replaced file's second name is not counted (the app removes it at the
  next unlock, and a stop just before a swap leaves it as a second name of the store itself); with no such copy nothing is added;
* the copies are counted by one folder listing and ``lstat`` only: never opened (R789), a link or a folder with the same name is
  not counted, another store's copies are not counted, and NOTHING is removed (R1035, R1039: only the erase path the person
  chooses removes them);
* both pages read the composite sentence back (app-core.js ``ooServerText`` for Settings, unlock.js ``atStartText`` at start).

Row 1226: after a refusal at the library's quiet point whose words end "opens as usual", a failed open no longer says "The app
could not open the library" as if it were the same moment: it says it did not open after all; and the at-start page splits
the refusal, the request sentence and the open's sentence into their own keys, in every locale.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src.database import encrypt_tool
from tests.js_source_helper import array_literal, function_source, page_source

ROOT = Path(__file__).resolve().parents[1]
LANGS = ("en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id")
TS = "20261222T101500Z"


def _locale(lang: str) -> dict:
    return json.loads((ROOT / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))


def _store(folder: Path, size: int = 4096) -> Path:
    p = folder / "corpus.db"
    p.write_bytes(b"\0" * size)
    return p


def _no_room(monkeypatch, free: int = 1024) -> None:
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda _where: free)


# --- the count -------------------------------------------------------------------------------------------------------------


def test_the_copies_an_earlier_run_left_are_counted_by_kind_and_size(tmp_path):
    p = _store(tmp_path)
    (tmp_path / f"pre-encrypt-{TS}-corpus.db").write_bytes(b"a" * 1000)
    (tmp_path / f"corpus.db.enc-{TS}").write_bytes(b"b" * 300)
    (tmp_path / "corpus.db.enc-20261101T000000Z").write_bytes(b"b" * 7)
    (tmp_path / f"corpus.db.replaced-{TS}").write_bytes(b"c" * 20)  # removed by the app at the next unlock: not counted
    assert encrypt_tool.leftover_copies_beside(p) == (307, 1000)


def test_what_is_not_such_a_copy_is_not_counted(tmp_path):
    p = _store(tmp_path)
    (tmp_path / f"pre-encrypt-{TS}-custody.db").write_bytes(b"x" * 100)  # another store's copy
    (tmp_path / "corpus.db.enc-yesterday").write_bytes(b"x" * 100)  # not the stamp the app writes
    (tmp_path / f"corpus.db.enc-{TS}.part").write_bytes(b"x" * 100)  # a name that only starts like one
    with contextlib.suppress(OSError):  # a trailing line break: never one (as enc_leftover.NAME); Windows refuses the name itself
        (tmp_path / f"corpus.db.enc-{TS}\n").write_bytes(b"x" * 100)
    (tmp_path / "corpus.db-wal").write_bytes(b"x" * 100)
    (tmp_path / f"pre-encrypt-{TS}-corpus.db.d").mkdir()
    (tmp_path / "corpus.db.enc-20261102T000000Z").mkdir()  # a folder of that name is not a copy
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(b"x" * 5000)
    with contextlib.suppress(OSError):  # a link is not counted, nor what it points at
        (tmp_path / f"corpus.db.enc-{TS}").symlink_to(target)
    assert encrypt_tool.leftover_copies_beside(p) == (0, 0)


def test_a_file_with_a_second_name_takes_no_room_and_is_not_counted(tmp_path):
    """Reads of #2775: deleting one name of a file that has another (the live store, another store, another copy) frees nothing, and
    the Delete under Import, Safety copies refuses it."""
    p = _store(tmp_path)
    other = tmp_path / "custody_log.db"
    other.write_bytes(b"x" * 5000)
    try:
        os.link(p, tmp_path / f"corpus.db.enc-{TS}")
        os.link(p, tmp_path / f"pre-encrypt-{TS}-corpus.db")
        os.link(other, tmp_path / "corpus.db.enc-20261201T000000Z")
        (tmp_path / "corpus.db.enc-20261202T000000Z").write_bytes(b"y" * 300)
        os.link(tmp_path / "corpus.db.enc-20261202T000000Z", tmp_path / "corpus.db.enc-20261203T000000Z")
    except OSError:
        pytest.skip("no hard links here")
    assert encrypt_tool.leftover_copies_beside(p) == (0, 0)


def test_the_unfinished_copies_are_the_ones_import_safety_copies_lists():
    """The sentence sends the person to Import, Safety copies for the ``.enc`` copies only: that list (enc_leftover.NAME) shows
    exactly those; the snapshot is sent to the folder that holds the store. R1039: "encrypted" is said from a copy's header, never its
    name, and these are counted by name only."""
    from src.database import enc_leftover

    assert enc_leftover.NAME.match(f"corpus.db.enc-{TS}")
    assert not enc_leftover.NAME.match(f"pre-encrypt-{TS}-corpus.db")
    assert "Import, Safety copies" in encrypt_tool.ROOM_LEFTOVERS
    assert "Import" not in encrypt_tool.ROOM_SNAPSHOTS and "folder that holds it" in encrypt_tool.ROOM_SNAPSHOTS
    assert " encrypted" not in encrypt_tool.ROOM_LEFTOVERS.lower() and "data folder" not in encrypt_tool.ROOM_SNAPSHOTS


def test_a_folder_that_cannot_be_listed_counts_nothing_and_never_raises(tmp_path):
    assert encrypt_tool.leftover_copies_beside(tmp_path / "gone" / "corpus.db") == (0, 0)


# --- the refusal -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("copies", [3, 2])
def test_a_room_refusal_names_the_room_each_kind_takes_and_removes_none(tmp_path, monkeypatch, copies):
    p = _store(tmp_path)
    snap, unfinished = tmp_path / f"pre-encrypt-{TS}-corpus.db", tmp_path / f"corpus.db.enc-{TS}"
    snap.write_bytes(b"z" * 4096)
    unfinished.write_bytes(b"z" * 2048)
    _no_room(monkeypatch)
    said = encrypt_tool.room_refusal("corpus", p, copies=copies)
    assert said is not None
    first = (encrypt_tool.NO_ROOM if copies == 3 else encrypt_tool.NO_ROOM_AT_START).split("{store}")[0]
    assert said.startswith(first), said
    tail = encrypt_tool.ROOM_LEFTOVERS.format(size="2.0 KB") + " " + encrypt_tool.ROOM_SNAPSHOTS.format(size="4.0 KB")
    assert said.endswith(" " + tail), said
    assert snap.exists() and unfinished.exists(), "a room check never removes a leftover copy"
    assert str(tmp_path) not in said, "the words name no path"


@pytest.mark.parametrize("kind", ["unfinished", "snapshot"])
def test_one_kind_alone_is_said_alone(tmp_path, monkeypatch, kind):
    p = _store(tmp_path)
    name = f"corpus.db.enc-{TS}" if kind == "unfinished" else f"pre-encrypt-{TS}-corpus.db"
    (tmp_path / name).write_bytes(b"z" * 2048)
    _no_room(monkeypatch)
    said = encrypt_tool.room_refusal("corpus", p, copies=2)
    words = encrypt_tool.ROOM_LEFTOVERS if kind == "unfinished" else encrypt_tool.ROOM_SNAPSHOTS
    other = encrypt_tool.ROOM_SNAPSHOTS if kind == "unfinished" else encrypt_tool.ROOM_LEFTOVERS
    assert said.endswith(" " + words.format(size="2.0 KB")), said
    assert other.split("{size}")[0] not in said


def test_with_no_copy_beside_it_the_refusal_is_the_room_sentence_alone(tmp_path, monkeypatch):
    p = _store(tmp_path)
    _no_room(monkeypatch)
    said = encrypt_tool.room_refusal("corpus", p, copies=2)
    assert said is not None and "copies left beside it" not in said and "pre-encrypt" not in said
    assert said.endswith("Nothing was changed for this store."), said


def test_with_room_the_copies_change_nothing(tmp_path, monkeypatch):
    p = _store(tmp_path)
    (tmp_path / f"corpus.db.enc-{TS}").write_bytes(b"z" * 10)
    _no_room(monkeypatch, free=10**12)
    assert encrypt_tool.room_refusal("corpus", p) is None


def test_the_copies_are_never_opened(tmp_path, monkeypatch):
    """R789: by listing and lstat only. An audit hook records any Python open of a file in the folder while the check runs."""
    p = _store(tmp_path)
    (tmp_path / f"pre-encrypt-{TS}-corpus.db").write_bytes(b"z" * 2048)
    _no_room(monkeypatch)
    opened: list[str] = []
    watching = [True]

    def hook(event, args):
        if (
            watching[0] and event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike))
            and str(tmp_path) in os.fsdecode(args[0])
        ):
            opened.append(os.fsdecode(args[0]))

    sys.addaudithook(hook)
    try:
        said = encrypt_tool.room_refusal("corpus", p)
    finally:
        watching[0] = False
    assert said and encrypt_tool.ROOM_SNAPSHOTS.split("{size}")[0] in said
    assert opened == [], opened


def test_the_new_sentences_are_keyed_in_every_locale():
    from src.api import unlock as unlock_mod

    keys = [encrypt_tool.ROOM_LEFTOVERS, encrypt_tool.ROOM_SNAPSHOTS, unlock_mod.AT_START_NOT_OPENED_AFTER_ALL]
    for lang in LANGS:
        d = _locale(lang)
        for k in keys:
            assert d.get(k), (lang, k)
            assert ("{size}" in k) == ("{size}" in d[k]), (lang, k)


# --- both pages read the sentences back ------------------------------------------------------------------------------------


def _node(script: str) -> str:
    run = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


def _fake_i18n(lang: str) -> str:
    return (
        "const L = " + json.dumps(_locale(lang), ensure_ascii=False) + ";\n"
        "globalThis.OOI18N = { t: (s) => L[s] || s, tf: (s, v) => (L[s] || s).replace(/\\{(\\w+)\\}/g, (m, k) => v[k] != null ? String(v[k]) : m) };\n"
        "globalThis.window = globalThis;\nconst t = OOI18N.t;\n"
    )


def _at_start(lang: str, words: str) -> str:
    js = page_source("unlock.html")
    # the page's own list of the refusals' sentences, and the two request sentences it adds (the server's, word for word)
    request = [encrypt_tool.AT_START_REQUEST_REMOVED, encrypt_tool.AT_START_REQUEST_LEFT]
    assert "const AT_START_SENTENCES = AT_START_REASONS.concat([" in js and all(json.dumps(r) in js for r in request)
    script = (
        _fake_i18n(lang)
        + "const AT_START_REASONS = " + array_literal(js, "AT_START_REASONS") + ";\n"
        + "const AT_START_SENTENCES = AT_START_REASONS.concat(" + json.dumps(request) + ");\n"
        + function_source(js, "atStartText") + "\n"
        "console.log(JSON.stringify(atStartText(" + json.dumps(words) + ")));\n"
    )
    return _node(script)


@pytest.mark.parametrize("lang", LANGS)
def test_the_start_page_reads_a_room_refusal_with_leftovers_back_in_every_locale(lang):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    room = encrypt_tool.NO_ROOM_AT_START.format(store="Corpus", needed="3.5 GB", free="1.2 GB")
    left = encrypt_tool.ROOM_LEFTOVERS.format(size="2.0 GB")
    snaps = encrypt_tool.ROOM_SNAPSHOTS.format(size="9.0 GB")
    d = _locale(lang)
    for words, want in (
        (room + " " + left + " " + snaps, ["2.0 GB", "9.0 GB"]),
        (room + " " + left, ["2.0 GB"]),
        (room + " " + snaps, ["9.0 GB"]),
        (room, []),
    ):
        said = _at_start(lang, words)
        if lang != "en":
            assert "Not enough free space" not in said and "left beside it" not in said and "pre-encrypt copies of" not in said, said
        assert "{" not in said and "3.5 GB" in said and "1.2 GB" in said, said
        if "2.0 GB" in want:
            assert d[encrypt_tool.ROOM_LEFTOVERS].replace("{size}", "2.0 GB") in said, said
        if "9.0 GB" in want:
            assert d[encrypt_tool.ROOM_SNAPSHOTS].replace("{size}", "9.0 GB") in said, said
        assert all((g in said) == (g in want) for g in ("2.0 GB", "9.0 GB")), said


@pytest.mark.parametrize("lang", LANGS)
def test_the_start_page_splits_a_refusal_the_request_and_the_failed_open_in_every_locale(lang):
    """Row 1226: the three sentences of a refusal at the quiet point whose open then failed are each a key of their own."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    from src.api import unlock as unlock_mod

    parts = [
        encrypt_tool.AT_START_OTHER_PROGRAM,
        encrypt_tool.AT_START_REQUEST_REMOVED,
        unlock_mod.AT_START_NOT_OPENED_AFTER_ALL,
    ]
    said = _at_start(lang, " ".join(parts))
    d = _locale(lang)
    assert said == " ".join(d[p] for p in parts), said


def test_settings_reads_a_room_refusal_with_leftovers_back():
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    import re

    core = (ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    size_re = re.search(r'const _OO_SIZE_RE = ("[^"\n]*");', core)
    assert size_re
    fr = _locale("fr")
    words = (
        encrypt_tool.NO_ROOM.format(store="Corpus", needed="3.5 GB", free="1.2 GB")
        + " " + encrypt_tool.ROOM_LEFTOVERS.format(size="2.0 GB")
        + " " + encrypt_tool.ROOM_SNAPSHOTS.format(size="9.0 GB")
    )
    script = (
        _fake_i18n("fr")
        + "function _sizeText(b) { return (b / 1073741824).toFixed(1) + ' Gio'; }\n"
        + "const _OO_SPACE_WHAT = {}; const _OO_SPACE_RES = [];\n"
        + "const _OO_SIZE_RE = " + size_re.group(1) + ";\n"
        + function_source(core, "ooServerText") + "\n"
        "console.log(JSON.stringify(ooServerText(" + json.dumps(words) + ")));\n"
    )
    said = _node(script)
    assert "Not enough free space" not in said and "left beside it" not in said and "pre-encrypt copies" not in said, said
    assert fr[encrypt_tool.ROOM_LEFTOVERS].replace("{size}", "2.0 Gio") in said, said
    assert fr[encrypt_tool.ROOM_SNAPSHOTS].replace("{size}", "9.0 Gio") in said, said
    # the offer to encrypt at the next start still sees the server's own words
    backup = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert 'said.startsWith("Not enough free space to encrypt the store")' in backup
    assert words.startswith("Not enough free space to encrypt the store")
