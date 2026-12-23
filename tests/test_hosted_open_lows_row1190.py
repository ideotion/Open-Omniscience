"""Row 1190: the lows left by row 1019's reads (PR #2729) on the hosted open of a plaintext file through sqlcipher3.

- A refused open whose close fails keeps its marking UNVERIFIED whatever the close raised (an interrupt included).
- A refusal because the name led to ANOTHER file by the end of the open, whose close then fails, marks that other file
  too (the open connection may be on it), and the connection's eventual close releases both.
- The lane merge's keyless-ATTACH check runs inside the same ``sqlite_opening()`` as the ATTACH (as ``connect.attach``).
- The seal tells this app's own holder ("try again") apart from a system that cannot tell."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database.connect import SharedOpenRefused, have_driver, hosted_holds

needs_driver = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="descriptor listing (/proc/self/fd, /dev/fd)")


@pytest.fixture(autouse=True)
def _hosting_state_restored():
    """A failing test must not leave process-wide markings keyed by a tmp file's (device, inode) behind for later tests:
    each count is put back to what it was before the test (passing tests assert their own release first). Stated limit:
    a connection a failed test left open releases later, into whatever then holds its (device, inode)."""
    counts, unverified = dict(connect_mod._HOSTED), set(connect_mod._UNVERIFIED)
    yield
    with connect_mod._hosted_locked():
        connect_mod._drain_releases_locked()
        for ident in set(connect_mod._HOSTED) | set(counts) | set(connect_mod._UNVERIFIED) | unverified:
            if ident in counts:
                connect_mod._HOSTED[ident] = counts[ident]
            else:
                connect_mod._HOSTED.pop(ident, None)
            if ident in unverified:
                connect_mod._UNVERIFIED.add(ident)
            else:
                connect_mod._UNVERIFIED.discard(ident)


def _plain(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    return path


def _stuck_opener(p: Path, kept: list, error: BaseException, before=None, on_close=None):
    from sqlcipher3 import dbapi2 as sqc

    def opener(factory):
        class Stuck(factory):
            fail = True

            def close(self):
                if on_close is not None:
                    on_close()
                if Stuck.fail:
                    raise error
                super().close()

        if before is not None:
            before()
        kept.append(sqc.connect(str(p), factory=Stuck))
        return kept[-1]

    return opener


@needs_driver
@posix_only
def test_an_interrupted_close_of_a_refused_open_keeps_the_marking_unverified(tmp_path, monkeypatch):
    """The close raising a ``BaseException`` that is not an ``Exception`` (an interrupt) used to skip the UNVERIFIED mark,
    so the next hosted open took a never-checked marking as a checked hosting and skipped the descriptor reads."""
    p = _plain(tmp_path / "store.db")
    answers = iter([0, 2])  # first read: alone; second read: a holder arrived during the open -> refused, then close
    real = connect_mod._descriptors_on

    def reads(ident):
        v = next(answers, None)
        return real(ident) if v is None else v

    monkeypatch.setattr(connect_mod, "_descriptors_on", reads)
    kept: list = []
    ident = connect_mod._file_ident(p)
    try:
        with pytest.raises(KeyboardInterrupt):  # the interrupt is not swallowed
            connect_mod.open_hosted(p, _stuck_opener(p, kept, KeyboardInterrupt()))
        assert hosted_holds(p), "a failed close must keep the marking"
        assert ident in connect_mod._UNVERIFIED, "an interrupted close left a never-checked marking read as checked"
    finally:
        if kept:
            type(kept[0]).fail = False
            kept[0].close()
    assert not hosted_holds(p)
    assert ident not in connect_mod._UNVERIFIED


@needs_driver
@posix_only
def test_a_name_swap_refusal_whose_close_fails_marks_the_file_the_name_led_to(tmp_path):
    """The connection may be on the file the name led to by the end of the open, which was never marked: while it stays
    open, no standard-library open of that file is allowed either; its close releases both files."""
    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    checked = connect_mod._file_ident(p)
    swapped = connect_mod._file_ident(other)
    kept: list = []
    at_close: list[bool] = []
    stray = None
    opener = _stuck_opener(p, kept, RuntimeError("simulated failed close"), before=lambda: os.replace(other, p),
                           on_close=lambda: at_close.append(hosted_holds(p)))
    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, opener)
        assert at_close == [True], "the swapped-in file was not marked before the refusal's close"
        assert connect_mod._HOSTED.get(checked) == 1 and connect_mod._HOSTED.get(swapped) == 1
        assert {checked, swapped} <= connect_mod._UNVERIFIED
        with pytest.raises(SharedOpenRefused):
            stray = sqlite3.connect(p)  # the name now leads to the swapped-in file, which the open connection is on
    finally:
        if kept:
            type(kept[0]).fail = False
            kept[0].close()
        if stray is not None:
            stray.close()
    assert checked not in connect_mod._HOSTED and swapped not in connect_mod._HOSTED
    assert not ({checked, swapped} & connect_mod._UNVERIFIED)
    sqlite3.connect(p).close()  # released: it opens


@needs_driver
def test_the_lane_merge_checks_inside_the_same_open_window_as_its_attach(tmp_path, monkeypatch):
    """Row 1190: ``lane_merge._attach`` reads the descriptors while an open is counted in flight (``sqlite_opening``), as
    ``connect.attach`` does, so a header read of R789 parks rather than closes during the check."""
    from sqlcipher3 import dbapi2 as sqc

    from src.backup import lane_merge

    p = _plain(tmp_path / "member.db")
    seen: list[int] = []
    real = connect_mod.keyless_attach_refusal

    def spy(conn, path):
        seen.append(connect_mod._hdr_opening)
        return real(conn, path)

    monkeypatch.setattr(connect_mod, "keyless_attach_refusal", spy)
    keyed = sqc.connect(":memory:")
    try:
        lane_merge._attach(keyed, p, [None])
        assert keyed.execute("SELECT x FROM inc.t").fetchone() == (1,)
    finally:
        keyed.close()
    assert seen and all(n > 0 for n in seen), seen


@needs_driver
@posix_only
def test_the_seal_tells_this_apps_holder_from_a_system_that_cannot_tell(tmp_path, monkeypatch):
    from src.backup import staged_key

    p = _plain(tmp_path / "corpus.db")
    held = sqlite3.connect(p)
    try:
        with pytest.raises(staged_key.StagedKeyError) as e:
            staged_key.seal_plaintext(p)
        assert str(e.value) == staged_key.IN_USE_HERE
    finally:
        held.close()
    monkeypatch.setattr(connect_mod, "_descriptors_on", lambda ident: -1)
    with pytest.raises(staged_key.StagedKeyError) as e:
        staged_key.seal_plaintext(p)
    assert str(e.value) == staged_key.NOT_PREPARED
    assert not staged_key.is_keyed(p) and not p.with_name(p.name + ".sealing").exists()


@needs_driver
@posix_only
def test_a_name_swap_refusal_whose_close_succeeds_leaves_neither_file_marked(tmp_path):
    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    checked = connect_mod._file_ident(p)
    swapped = connect_mod._file_ident(other)
    kept: list = []
    at_close: list[bool] = []
    def on_close():
        at_close.append(hosted_holds(p))
        type(kept[0]).fail = False  # this close succeeds

    with pytest.raises(SharedOpenRefused):
        connect_mod.open_hosted(p, _stuck_opener(p, kept, RuntimeError("unused"), before=lambda: os.replace(other, p),
                                                 on_close=on_close))
    assert at_close == [True]
    assert checked not in connect_mod._HOSTED and swapped not in connect_mod._HOSTED
    assert not ({checked, swapped} & connect_mod._UNVERIFIED)


@needs_driver
def test_a_check_that_cannot_run_is_a_counted_failure_never_a_key_question(tmp_path, monkeypatch):
    """Row 1190: an unexpected error from the keyless-ATTACH check, now inside the key loop, is never read as a wrong key
    ("encrypted and none of the passphrases open it", false for a plaintext member): it is "could not be checked"."""
    from sqlcipher3 import dbapi2 as sqc

    from src.backup import lane_merge

    p = _plain(tmp_path / "member.db")

    def boom(_conn, _path):
        raise OSError("simulated")

    monkeypatch.setattr(connect_mod, "keyless_attach_refusal", boom)
    keyed = sqc.connect(":memory:")
    try:
        with pytest.raises(lane_merge.LaneMergeError) as caught:
            lane_merge._attach(keyed, p, [None])
        assert not isinstance(caught.value, lane_merge.LaneMemberInUse)
        assert "could not be checked" in str(caught.value)
    finally:
        keyed.close()


@needs_driver
@posix_only
def test_a_close_that_released_and_then_raised_leaves_no_stale_unverified_mark(tmp_path, monkeypatch):
    """An interrupt AFTER the refusal's close succeeded and gave the marking back: nothing is still hosted, so nothing
    is marked as unverified (a stale mark would refuse the next pair of hosted opens of the file). Guards a branch this
    row adds (on the base, the interrupt was not caught at all)."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    answers = iter([0, 2])
    real = connect_mod._descriptors_on

    def reads(ident):
        v = next(answers, None)
        return real(ident) if v is None else v

    monkeypatch.setattr(connect_mod, "_descriptors_on", reads)

    def opener(factory):
        class Late(factory):
            def close(self):
                super().close()
                raise KeyboardInterrupt

        return sqc.connect(str(p), factory=Late)

    ident = connect_mod._file_ident(p)
    with pytest.raises(KeyboardInterrupt):
        connect_mod.open_hosted(p, opener)
    assert not hosted_holds(p)
    assert ident not in connect_mod._UNVERIFIED


@needs_driver
@posix_only
def test_a_swap_onto_a_file_already_hosted_keeps_its_verified_standing(tmp_path):
    """The swapped-in file is hosted and verified by a live connection: the refused open adds its count and takes it back,
    the file stays out of the unverified set, and a standard open of it stays refused throughout."""
    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    holder = connect_mod.connect(other, sqlcipher_host=True)  # hosted and checked
    swapped = connect_mod._file_ident(other)
    kept: list = []
    seen: list[tuple] = []

    def on_close():
        seen.append((connect_mod._HOSTED.get(swapped), swapped in connect_mod._UNVERIFIED))
        type(kept[0]).fail = False

    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, _stuck_opener(p, kept, RuntimeError("unused"),
                                                     before=lambda: os.replace(other, p), on_close=on_close))
        assert seen == [(2, False)]
        assert connect_mod._HOSTED.get(swapped) == 1 and swapped not in connect_mod._UNVERIFIED
        with pytest.raises(SharedOpenRefused):
            sqlite3.connect(p)  # the name leads to the hosted file
    finally:
        holder.close()
    assert swapped not in connect_mod._HOSTED


@needs_driver
@posix_only
def test_the_refused_open_is_marked_unverified_before_its_close_is_tried(tmp_path, monkeypatch):
    """Row 1190 (read on ee22513bd): the mark comes BEFORE the close, so an interrupt anywhere in the close's handling
    cannot leave the never-checked marking read as checked."""
    p = _plain(tmp_path / "store.db")
    answers = iter([0, 2])
    real = connect_mod._descriptors_on

    def reads(ident):
        v = next(answers, None)
        return real(ident) if v is None else v

    monkeypatch.setattr(connect_mod, "_descriptors_on", reads)
    kept: list = []
    ident = connect_mod._file_ident(p)
    seen: list[bool] = []
    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, _stuck_opener(p, kept, RuntimeError("simulated failed close"),
                                                     on_close=lambda: seen.append(ident in connect_mod._UNVERIFIED)))
        assert seen == [True], "the close was tried before the marking was set as never verified"
    finally:
        if kept:
            type(kept[0]).fail = False
            kept[0].close()
    assert ident not in connect_mod._UNVERIFIED and not hosted_holds(p)


@needs_driver
@posix_only
def test_a_refused_second_open_of_a_verified_file_leaves_it_verified(tmp_path):
    """Row 1190 (read on 057b9173d): a verified hosting is open and a second hosted open of the same file is refused
    because the name led elsewhere during the open. Its close succeeds: the verified file keeps its standing, so a later
    hosted open of it is not refused while the first holder lives."""
    from sqlcipher3 import dbapi2 as sqc

    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    holder = connect_mod.connect(p, sqlcipher_host=True)  # hosted and checked
    ident = connect_mod._file_ident(p)
    swapped = connect_mod._file_ident(other)

    def opener(factory):
        conn = sqc.connect(str(p), factory=factory)
        os.rename(p, tmp_path / "moved.db")
        os.replace(other, p)  # the name now leads to another file
        return conn

    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, opener)
        os.replace(p, tmp_path / "other-back.db")
        os.rename(tmp_path / "moved.db", p)
        assert connect_mod._HOSTED.get(ident) == 1 and ident not in connect_mod._UNVERIFIED
        assert swapped not in connect_mod._HOSTED and swapped not in connect_mod._UNVERIFIED
        again = connect_mod.connect(p, sqlcipher_host=True)
        again.close()
    finally:
        holder.close()
    assert ident not in connect_mod._HOSTED and ident not in connect_mod._UNVERIFIED


@needs_driver
@posix_only
def test_a_failed_close_beside_a_verified_holder_marks_the_file_again(tmp_path):
    """Row 1190 (read on d65f74084): a refused second open of a verified file whose close fails holds a count that may
    never be given back, so the file stops reading as verified until every count is gone."""
    p = _plain(tmp_path / "store.db")
    other = _plain(tmp_path / "other.db")
    holder = connect_mod.connect(p, sqlcipher_host=True)  # hosted and checked
    ident = connect_mod._file_ident(p)
    kept: list = []

    def swap():  # the name leads to another file by the end of the open: refused
        os.rename(p, tmp_path / "moved.db")
        os.replace(other, p)

    opener = _stuck_opener(p, kept, RuntimeError("simulated failed close"))

    def open_then_swap(factory):
        conn = opener(factory)
        swap()
        return conn

    try:
        with pytest.raises(SharedOpenRefused):
            connect_mod.open_hosted(p, open_then_swap)
        assert connect_mod._HOSTED.get(ident) == 2 and ident in connect_mod._UNVERIFIED
    finally:
        os.replace(p, tmp_path / "other-back.db")
        os.rename(tmp_path / "moved.db", p)
        if kept:
            type(kept[0]).fail = False
            kept[0].close()
        holder.close()
    assert ident not in connect_mod._HOSTED and ident not in connect_mod._UNVERIFIED


@needs_driver
def test_a_plaintext_member_that_fails_to_attach_is_never_a_key_question(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqc

    from src.backup import lane_merge

    p = tmp_path / "member.db"
    p.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4080)  # reads as plaintext SQLite by its header, attaches as nothing
    monkeypatch.setattr(connect_mod, "keyless_attach_refusal", lambda _c, _p: None)
    keyed = sqc.connect(":memory:")
    try:
        with pytest.raises(lane_merge.LaneMergeError) as caught:
            lane_merge._attach(keyed, p, [None])
        assert "passphrase" not in str(caught.value)
    finally:
        keyed.close()
