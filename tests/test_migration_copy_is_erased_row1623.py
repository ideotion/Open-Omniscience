"""
Row 1623 (R1236): ``open-omniscience migrate-countries`` keeps a whole copy of the library in ``backups/pre-country-form-<time>/``
beside it. In a data folder that holds other things too, a panic erase and the Secure uninstall left that copy without a word. Both
now know it by the folder's name AND the file's, never by ``backups`` alone: it is overwritten and removed, or named with its place.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.backup import country_migration as M
from src.safety import crypto_erase, data_scope
from src.safety import uninstall as U
from src.safety import uninstall_library as L
from tests.os_scope import scope_os
from tests.test_erase_encryption_state_r819 import _forget_evidence, _no_evidence_from_other_tests  # noqa: F401 - the fixture is autouse
from tests.test_erase_r865_rows515_517 import _watch

MARK = b"ROW-1623-WITNESS-" * 64
STAMP = "20261225T101010Z"
OTHER = "20261224T101010Z"
WHOLE = crypto_erase.plaintext_body_rewrite_supported()
posix_only = pytest.mark.skipif(not WHOLE, reason="POSIX: an open file can lose its name, and folder handles")


def _plain(path: Path, mark: bytes = MARK) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table t(x blob)")
    con.executemany("insert into t values (?)", [(mark,)] * 60)
    con.commit()
    con.close()
    return path


def _copy_of(lib: Path, stamp: str = STAMP, *, under: Path | None = None) -> Path:
    """The copy where the command puts it, by the command's own name for it."""
    return _plain((under or lib.parent / "backups") / f"pre-country-form-{stamp}" / M.backup_name(lib, stamp))


@pytest.fixture
def data(tmp_path, monkeypatch):
    """A data folder the person chose, holding a file of theirs: the erase keeps to the app's own there."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    top = Path(os.path.realpath(tmp_path)) / "shared"
    _plain(top / "open_omniscience.db")
    (top / "mine.txt").write_text("the person's own", encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(top))
    assert data_scope.folder_scope(top)["broad"]
    return top


def _erase(data: Path) -> dict:
    _forget_evidence()
    return crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)


def _uninstall(tmp_path: Path, data: Path) -> str:
    scope = data_scope.folder_scope(data)
    return _watch(tmp_path, {"files": [], "venv": None, "wipe_data_dir": str(data), "app_only": U._app_only(scope),
                             "shaped_spec": U._shaped_spec(scope), "keys_spec": U._keys_spec(), **U._kept_copies(str(data))})


ERASERS = pytest.mark.parametrize("eraser", ["wipe", "uninstall"])


def _run(eraser: str, tmp_path: Path, data: Path) -> str:
    """What the eraser says, as text."""
    if eraser == "uninstall":
        return _uninstall(tmp_path, data)
    rep = _erase(data)
    return f"{rep['limit']} {rep['overwrite_failures']}"


def test_the_command_s_own_names_are_the_ones_looked_for(tmp_path):
    """The rule and the command are held together: a changed name in one fails here."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lib = tmp_path / "my library.db"
    copy = _copy_of(lib, stamp)
    (copy.with_name(copy.name + ".partial")).touch()
    found, unseen = data_scope.kept_copies(tmp_path, {lib.stem})
    assert unseen == [] and found == [(f"backups/{copy.parent.name}/{n}", os.path.realpath(copy.with_name(n)), True, False) for n in (copy.name, copy.name + ".partial")]
    src = Path(M.__file__).read_text(encoding="utf-8")
    assert '"backups" / f"pre-country-form-{stamp}"' in src and 'strftime("%Y%m%dT%H%M%SZ")' in src


@ERASERS
def test_the_copy_goes_and_the_folders_it_leaves_empty(tmp_path, data, eraser):
    copy = _copy_of(data / "open_omniscience.db")
    (copy.with_name(copy.name + ".partial")).write_bytes(MARK)
    second = _copy_of(data / "open_omniscience.db", OTHER)
    said = _run(eraser, tmp_path, data)
    assert not copy.exists() and not second.exists() and not (data / "backups").exists(), said
    assert (data / "mine.txt").exists() and str(copy.parent) not in said, said


@posix_only
@ERASERS
def test_it_is_overwritten_in_full_before_its_name_goes(tmp_path, data, eraser):
    copy = _copy_of(data / "open_omniscience.db")
    with copy.open("rb") as held:
        _run(eraser, tmp_path, data)
        left = held.read()
    assert not copy.exists() and len(left) > 40_000 and MARK[:34] not in left and not left.startswith(b"SQLite")


@ERASERS
def test_a_person_s_own_backups_folder_is_never_touched(tmp_path, data, eraser):
    lib = data / "open_omniscience.db"
    good = M.backup_name(lib, STAMP)
    kept = [
        data / "backups" / "holiday.db",
        data / "backups" / "pre-country-form-notes" / good,                                   # no time in the folder's name
        data / "backups" / f"pre-country-form-{OTHER}" / good,                                # another run's time
        data / "backups" / f"pre-country-form-{STAMP}" / "notes.txt",
        data / "backups" / f"pre-country-form-{STAMP}" / good.replace("open_omniscience", "somebody_else"),
        data / "backups" / f"pre-country-form-{STAMP}" / (good + ".txt"),
        data / "backups" / good,                                                               # not in a folder of its own
        data / "my backups" / f"pre-country-form-{STAMP}" / good,
    ]
    for p in kept:
        _plain(p)
    copy = _copy_of(lib)
    before = {p: p.read_bytes() for p in kept}
    said = _run(eraser, tmp_path, data)
    assert not copy.exists() and {p: p.read_bytes() for p in kept} == before, said


@posix_only
@ERASERS
@pytest.mark.parametrize("at", ["backups", "time", "file"])
def test_behind_a_link_it_is_named_and_not_entered(tmp_path, data, eraser, at):
    far = Path(os.path.realpath(tmp_path)) / "far"
    copy = _copy_of(data / "open_omniscience.db", under=far)
    if at == "backups":
        (data / "backups").symlink_to(far)
    elif at == "time":
        (data / "backups").mkdir()
        (data / "backups" / copy.parent.name).symlink_to(copy.parent)
    else:   # the person moved the copy itself and left a link in its place
        (data / "backups" / copy.parent.name).mkdir(parents=True)
        (data / "backups" / copy.parent.name / copy.name).symlink_to(copy)
    said = _run(eraser, tmp_path, data)
    assert MARK[:34] in copy.read_bytes()
    assert (f".../{copy.parent.name}/{copy.name}" if eraser == "uninstall" else str(copy.parent)) in said and ("NOT COMPLETE" in said or crypto_erase._MIGRATION_COPY_SENTENCE in said), said


@pytest.fixture
def silent(data, monkeypatch):
    """``backups`` in the data folder is a drive that does not answer: every look at it, or below it, waits."""
    top, hold, waits = str(data / "backups"), threading.Event(), []
    (data / "backups").mkdir()
    monkeypatch.setattr(crypto_erase, "_BOOK_ANSWER_S", 0.2)

    def _wait(real):
        def look(p, *a, **k):
            if isinstance(p, (str, Path)) and (str(p) == top or str(p).startswith(top + os.sep)):
                waits.append(threading.current_thread() is threading.main_thread())
                hold.wait(20)
            return real(p, *a, **k)
        return look

    scope_os(monkeypatch, data_scope, **{n: _wait(getattr(os, n)) for n in ("listdir", "lstat", "stat")})
    monkeypatch.setattr(crypto_erase, "_kind", _wait(crypto_erase._kind))
    yield data
    hold.set()
    assert waits and not any(waits), "the erase itself waited for the drive"


def test_no_eraser_waits_for_a_drive_that_does_not_answer(silent, tmp_path):
    """Nothing before the keys may hang on it, the look for another library in ``_panic_cli`` included, and it is said."""
    assert data_scope.stores_in(silent) == ["open_omniscience.db"]
    plan = U._kept_copies(str(silent))
    assert plan == {"kept_copies": [], "kept_linked": [], "kept_unchecked": [str(silent / "backups")]}
    unseen: list[str] = []
    assert L._copies(str(silent / "open_omniscience.db"), unseen) == [] and unseen == [str(silent / "backups")]
    rep = _erase(silent)
    assert str(silent / "backups") in rep["overwrite_failures"] and rep["unlisted_folders"] == 1 and rep["migration_copy_left"] == []


@pytest.mark.parametrize("whole", [False, True])
def test_the_uninstall_says_what_it_could_not_look_into(tmp_path, data, monkeypatch, whole):
    _copy_of(data / "open_omniscience.db")
    monkeypatch.setattr(data_scope, "kept_copies", lambda folder, _stems: ([], [str(folder / "backups")]))
    said = _uninstall(tmp_path, data) if not whole else _watch(tmp_path, {
        "files": [], "venv": None, "wipe_data_dir": str(data), "app_only": None, "keys_spec": U._keys_spec(), **U._kept_copies(str(data))})
    assert "MAY BE INCOMPLETE" in said, said


@posix_only
@ERASERS
@pytest.mark.parametrize("beside", ["loop", "unplugged", "silent"])
def test_one_time_folder_that_cannot_be_looked_at_does_not_spare_the_others(tmp_path, data, monkeypatch, eraser, beside):
    copy = _copy_of(data / "open_omniscience.db")
    bad, hold = data / "backups" / f"pre-country-form-{OTHER}", threading.Event()
    bad.symlink_to(bad if beside == "loop" else tmp_path / "not there")
    if beside == "silent":
        monkeypatch.setattr(crypto_erase, "_BOOK_ANSWER_S", 0.5)
        scope_os(monkeypatch, data_scope, listdir=lambda p: hold.wait(20) and [] if Path(p) == bad else os.listdir(p))
    try:
        rep = _erase(data) if eraser == "wipe" else None
        said = rep["limit"] if rep else _uninstall(tmp_path, data)
    finally:
        hold.set()
    assert not copy.exists() and bad.is_symlink(), said
    if rep:
        assert str(bad) in rep["overwrite_failures"] and rep["unlisted_folders"] == 1
    else:
        assert "MAY BE INCOMPLETE" in said, said


@posix_only
def test_beside_a_link_to_the_library_it_is_said_when_nobody_could_look(tmp_path, data, monkeypatch):
    links = Path(os.path.realpath(tmp_path)) / "links"
    links.mkdir()
    (links / "open_omniscience.db").symlink_to(data / "open_omniscience.db")
    (links / "backups").symlink_to(tmp_path / "unplugged")
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: links / "open_omniscience.db")
    lib = L.plan_library(str(data), wiping=True, broad=False)
    assert lib and lib["what"] == "copies" and lib["copies"] == [] and lib["unchecked"] == [str(links / "backups")]


@posix_only
def test_a_folder_removed_whole_names_the_copy_its_link_led_to(tmp_path, data):
    """The link goes with the folder, so the real place is the only pointer to it."""
    far = Path(os.path.realpath(tmp_path)) / "far"
    copy = _copy_of(data / "open_omniscience.db", under=far)
    (data / "backups").symlink_to(far)
    said = _watch(tmp_path, {"files": [], "venv": None, "wipe_data_dir": str(data), "app_only": None, "keys_spec": U._keys_spec(),
                             **U._kept_copies(str(data))})
    assert not data.exists() and copy.exists() and f"not erased, still at .../{copy.parent.name}/{copy.name}:" in said and "NOT COMPLETE" in said, said


@posix_only
@ERASERS
def test_one_behind_a_link_that_did_go_is_not_said_to_be_left(tmp_path, data, monkeypatch, eraser):
    """The library moved to a big disk with its backups, both linked: its own folder's sweep takes the copy (wipe). A link inside
    the data folder that goes whole (uninstall)."""
    if eraser == "wipe":
        big = Path(os.path.realpath(tmp_path)) / "big"
        big.mkdir()
        os.replace(data / "open_omniscience.db", big / "open_omniscience.db")
        (data / "open_omniscience.db").symlink_to(big / "open_omniscience.db")
        copy = _copy_of(big / "open_omniscience.db")
        (data / "backups").symlink_to(big / "backups")
        rep = _erase(data)
        assert rep["migration_copy_left"] == [], rep["limit"]
    else:
        copy = _copy_of(data / "open_omniscience.db", under=data / "other")
        (data / "backups").symlink_to(data / "other")
        said = _watch(tmp_path, {"files": [], "venv": None, "wipe_data_dir": str(data), "app_only": None, "keys_spec": U._keys_spec(),
                                 **U._kept_copies(str(data))})
        assert "migrate-countries" not in said, said
    assert not copy.exists()


@posix_only
def test_one_on_a_drive_that_goes_away_during_the_erase_stays_named(tmp_path, data, monkeypatch):
    far = Path(os.path.realpath(tmp_path)) / "far"
    copy = _copy_of(data / "open_omniscience.db", under=far)
    (data / "backups").symlink_to(far)
    looked = crypto_erase._kept_copies

    def then_gone(*a, **k):
        out = looked(*a, **k)
        if far.exists():
            far.rename(far.with_name("unplugged"))
        return out

    monkeypatch.setattr(crypto_erase, "_kept_copies", then_gone)
    assert _erase(data)["migration_copy_left"] == [str(copy.parent)]


@ERASERS
def test_one_on_a_drive_mounted_in_the_data_folder_stays_named_when_it_goes(tmp_path, data, monkeypatch, eraser):
    """Its real place is inside the folder, but no erase enters another drive: not there means the drive went."""
    copy = _copy_of(data / "open_omniscience.db")
    name = f"backups/{copy.parent.name}/{copy.name}"
    monkeypatch.setattr(data_scope, "kept_copies", lambda folder, _stems: ([data_scope.KeptCopy(name, str(copy), False, True)], []))
    plan = U._kept_copies(str(data))
    shutil.rmtree(data / "backups")
    if eraser == "wipe":
        assert _erase(data)["migration_copy_left"] == [str(copy.parent)]
    else:
        said = _watch(tmp_path, {"files": [], "venv": None, "wipe_data_dir": str(data), "app_only": None, "keys_spec": U._keys_spec(), **plan})
        assert copy.name in said and "NOT COMPLETE" in said, said


def test_a_hostile_folder_name_prints_as_an_escape():
    said = crypto_erase.migration_copy_sentence({"migration_copy_left": ["/x/d\udce9\nTHE ERASE IS COMPLETE\x1b[2J é"]})
    assert said.isprintable() and said.encode("utf-8") and said.endswith('é".') and "\\n" in said


@posix_only
@ERASERS
def test_a_link_called_backups_with_none_in_it_is_not_said(tmp_path, data, eraser):
    (tmp_path / "far").mkdir()
    (data / "backups").symlink_to(tmp_path / "far")
    said = _run(eraser, tmp_path, data)
    assert str(data / "backups") not in said and (data / "backups").is_symlink(), said


@posix_only
@ERASERS
def test_a_stop_between_its_two_names_leaves_neither(tmp_path, data, eraser):
    copy = _copy_of(data / "open_omniscience.db")
    os.link(copy, copy.with_name(copy.name + ".partial"))
    with copy.open("rb") as held:
        said = _run(eraser, tmp_path, data)
        left = held.read()
    assert not (data / "backups").exists() and MARK[:34] not in left, said


@posix_only
@ERASERS
def test_one_with_a_name_elsewhere_is_never_said_to_be_gone(tmp_path, data, eraser):
    copy = _copy_of(data / "open_omniscience.db")
    os.link(copy, tmp_path / "another-name.db")
    said = _run(eraser, tmp_path, data)
    assert MARK[:34] in (tmp_path / "another-name.db").read_bytes()
    if eraser == "wipe":   # it keeps the name, and names the folder
        assert copy.exists() and f"{crypto_erase._MIGRATION_COPY_SENTENCE} \"{copy.parent}\"." in said, said
    else:   # the uninstall's rule for every such file (row 438): the name goes, and what may remain is said
        assert not copy.exists() and "their contents may remain under that other name (count: 1): THE ERASE IS NOT COMPLETE" in said, said


@pytest.mark.parametrize("linked", [False, pytest.param(True, marks=posix_only)])
def test_beside_a_library_kept_elsewhere(tmp_path, data, monkeypatch, linked):
    """The panic erase takes it there too, and beside a link the library is opened by; the uninstall, which never erases a copy
    beside a library kept elsewhere (row 1499), names it."""
    top = Path(os.path.realpath(tmp_path))
    lib = _plain(top / "elsewhere" / "library.db")
    opened = lib
    if linked:
        opened = top / "links" / "library.db"
        opened.parent.mkdir()
        opened.symlink_to(lib)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{opened}")
    copy = _copy_of(opened)
    theirs = _plain(copy.parent.parent / "holiday.db")
    assert L._copies(str(opened)) == [str(copy)]
    paths = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda *a, **k: {**paths(*a, **k), "main_db": opened})
    rep = _erase(data)
    assert not copy.exists() and not copy.parent.exists() and theirs.exists(), rep["limit"]


def test_a_folder_an_erase_did_not_reach_names_it(data):
    copy = _copy_of(data / "open_omniscience.db")
    assert f"backups/{copy.parent.name}/{copy.name}" in data_scope.stores_in(data)


def test_both_pages_name_it_and_never_call_that_result_clean():
    from tests.js_source_helper import function_source

    root = Path(__file__).resolve().parents[1] / "src" / "static"
    unlock, backup = ((root / n).read_text(encoding="utf-8") for n in ("unlock.js", "app-backup.js"))
    assert "migration_copy_left" in function_source(unlock, "_eraseClean") and crypto_erase._MIGRATION_COPY_SENTENCE in function_source(unlock, "_lockPanicLines")
    assert "!migrationLeft.length &&" in backup and crypto_erase._MIGRATION_COPY_SENTENCE in backup
