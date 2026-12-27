"""A cancelled backup removes the files it wrote itself, by its own record of them, and nothing else in the folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
from pathlib import Path

import pytest

import src.backup.stream_backup as sb
from src.backup import regular_file, volumes
from src.backup.stream_backup import (
    BUILDING_NAME,
    cleanup_cancelled_build,
    read_stream_backup,
    verify_stream_backup,
)
from src.backup.volumes import MANIFEST_NAME, VolumeError, VolumeStopped
from tests.os_scope import scope_os
from tests.test_stream_backup import VOL, _backup, _interrupt_after, _make_corpus


def _files(dest: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in dest.iterdir()}


def _change(corpus: Path, at: int) -> None:
    data = bytearray(corpus.read_bytes())
    data[at] ^= 0xFF
    corpus.write_bytes(bytes(data))


def _log(dest: Path) -> dict:
    return json.loads((dest / BUILDING_NAME).read_text(encoding="utf-8"))


def _as_an_earlier_version(dest: Path, version: str) -> None:
    """The resume log as that version wrote it."""
    log = _log(dest)
    del log["written_tokens"], log["written_parity"]
    if version == "0.5.0":
        log.pop("finalizing", None)
    (dest / BUILDING_NAME).write_text(json.dumps(log), encoding="utf-8")


LOGS = pytest.mark.parametrize("log_of", ["this version", "0.7.0", "0.5.0"])


@pytest.fixture()
def corpus(tmp_path) -> Path:
    path = tmp_path / "corpus.db"
    _make_corpus(path)
    return path


def _once(tmp_path_factory, name: str, make) -> Path:
    """``make``'s folder, built once for the file: each test works on its own copy of it."""
    base = tmp_path_factory.getbasetemp() / name
    if not base.is_dir():
        base.mkdir()
        _make_corpus(base / "corpus.db")
        make(base)
    return base


def _copy(base: Path, tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    shutil.copy2(base / "corpus.db", tmp_path / "corpus.db")
    shutil.copytree(base / "dest", tmp_path / "dest")
    return tmp_path / "dest", _files(base / "before")


@pytest.fixture()
def earlier(tmp_path, tmp_path_factory) -> tuple[Path, dict[str, bytes]]:
    """A finished backup, and a refresh of it stopped after it wrote volumes of its own."""
    return _copy(_once(tmp_path_factory, "earlier", _make_earlier), tmp_path)


def _make_earlier(base: Path) -> None:
    dest, corpus = base / "dest", base / "corpus.db"
    _backup(base, dest, corpus)
    shutil.copytree(dest, base / "before")
    before = _files(dest)
    for i in range(3):
        _change(corpus, i * VOL + 5)
    with pytest.raises(VolumeStopped):
        _backup(base, dest, corpus, should_stop=_interrupt_after(3))
    assert set(_files(dest)) - set(before) - {BUILDING_NAME}, "the refresh wrote volumes of its own"


def _edit(dest: Path, change) -> None:
    m = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    change(m)
    (dest / MANIFEST_NAME).write_text(json.dumps(m), encoding="utf-8")


def _drop_a_digit(m: dict) -> None:
    v = m["volumes"][0]
    v["name"] = v["name"].replace("vol-", "vol-f", 1)[:-7] + ".ooenc"


HARMS = pytest.mark.parametrize("harm", [
    pytest.param(lambda d: None, id="sound"),
    pytest.param(lambda d: (d / MANIFEST_NAME).write_text('{"kind": "oo-vol', encoding="utf-8"), id="cut short"),
    pytest.param(lambda d: (d / MANIFEST_NAME).write_bytes(b""), id="empty"),
    pytest.param(lambda d: (d / MANIFEST_NAME).write_text("[]", encoding="utf-8"), id="another shape"),
    pytest.param(lambda d: _edit(d, lambda m: m["signature"].update(signature="00" * 64)), id="signature does not verify"),
    pytest.param(lambda d: _edit(d, lambda m: m.pop("signature")), id="unsigned"),
    pytest.param(lambda d: _edit(d, lambda m: m["volumes"].append({"slice": 1})), id="an entry with no name"),
    pytest.param(lambda d: _edit(d, lambda m: m.update(volumes=m["volumes"][:1])), id="a shorter list"),
    pytest.param(lambda d: _edit(d, lambda m: m.update(volumes=[])), id="an empty list"),
    pytest.param(lambda d: _edit(d, _drop_a_digit), id="one other name"),
    pytest.param(lambda d: (d / MANIFEST_NAME).write_text('{"kind": "oo-volumes-2"}', encoding="utf-8"), id="no list"),
    pytest.param(lambda d: _edit(d, lambda m: m.update(kind="oo-volumes-1", volumes=m["volumes"][:1])), id="another kind"),
])


@HARMS
@LOGS
def test_the_earlier_backup_is_left_as_it_was(earlier, tmp_path, harm, log_of):
    dest, before = earlier
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    harm(dest)
    now = _files(dest)[MANIFEST_NAME]
    cleanup_cancelled_build(dest)
    after = _files(dest)
    assert after.pop(MANIFEST_NAME) == now, "the manifest itself is never removed or written"
    assert {n: after.get(n) for n in before if n != MANIFEST_NAME} == {n: b for n, b in before.items() if n != MANIFEST_NAME}
    if log_of == "this version":
        assert set(after) == set(before) - {MANIFEST_NAME}, "and what the cancelled refresh wrote is gone"
    (dest / MANIFEST_NAME).write_bytes(before[MANIFEST_NAME])
    assert verify_stream_backup(dest, "pw")["ok"] is True


@LOGS
def test_a_manifest_that_is_not_a_file_costs_nothing(earlier, log_of):
    dest, before = earlier
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    (dest / MANIFEST_NAME).rename(dest / "aside")
    (dest / MANIFEST_NAME).mkdir()
    cleanup_cancelled_build(dest)
    (dest / MANIFEST_NAME).rmdir()
    (dest / "aside").rename(dest / MANIFEST_NAME)
    after = _files(dest)
    assert {n: after.get(n) for n in before} == before


def _io_error_on(monkeypatch, name: str) -> None:
    """The drive answers with an error when the file called ``name`` is opened for reading where the app opens it."""
    real = os.open

    def _open(path, *a, **k):
        if os.path.basename(os.fspath(path)) == name:
            raise OSError(errno.EIO, "Input/output error")
        return real(path, *a, **k)

    for module in (volumes, regular_file):  # the manifest is opened in the first, a build's log through the second
        scope_os(monkeypatch, module, open=_open)


@LOGS
def test_a_read_error_on_the_earlier_manifest_costs_nothing(earlier, tmp_path, monkeypatch, log_of):
    dest, before = earlier
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    with monkeypatch.context() as m:
        _io_error_on(m, MANIFEST_NAME)
        with pytest.raises((OSError, VolumeError)):
            sb.load_manifest(dest)
        cleanup_cancelled_build(dest)
    after = _files(dest)
    assert {n: after.get(n) for n in before} == before
    if log_of != "this version":  # nothing could be told then; it can now
        cleanup_cancelled_build(dest)
    assert _files(dest) == before
    staged = read_stream_backup(dest, "pw", staging_root=tmp_path / "st")
    assert staged is not None


def test_a_log_that_cannot_be_read_removes_nothing(earlier, monkeypatch):
    dest, _before = earlier
    now = _files(dest)
    with monkeypatch.context() as m:
        _io_error_on(m, BUILDING_NAME)
        assert cleanup_cancelled_build(dest) == 0
    assert _files(dest) == now


@LOGS
def test_a_log_left_beside_a_finished_backup_never_costs_it(tmp_path, corpus, monkeypatch, log_of):
    """The run was stopped between the finished manifest and the removal of its log: the volumes it names are the backup."""
    dest = tmp_path / "dest"
    real = Path.unlink

    def _unlink(self, *a, **k):
        if self.name == BUILDING_NAME:
            raise KeyboardInterrupt
        return real(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", _unlink)
        with pytest.raises(KeyboardInterrupt):
            _backup(tmp_path, dest, corpus)
    assert _log(dest)["finalizing"] is True and _log(dest)["written_tokens"]
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    before = _files(dest)

    with monkeypatch.context() as m:
        _io_error_on(m, MANIFEST_NAME)
        assert cleanup_cancelled_build(dest) == 0
    assert _files(dest) == before
    # a refresh that goes on from that log does not take the finished backup's volumes for its own
    _change(corpus, 5)
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(4))
    assert len(_log(dest)["written_tokens"]) == 1
    with monkeypatch.context() as m:
        _io_error_on(m, MANIFEST_NAME)
        assert cleanup_cancelled_build(dest) > 0
    before.pop(BUILDING_NAME)
    assert _files(dest) == before and verify_stream_backup(dest, "pw")["ok"] is True


@pytest.fixture()
def finished_with_its_log(tmp_path, tmp_path_factory) -> tuple[Path, dict[str, bytes]]:
    """A finished backup whose log could not be removed, and what the folder held then without that log."""
    return _copy(_once(tmp_path_factory, "finished", _make_finished_with_its_log), tmp_path)


def _make_finished_with_its_log(base: Path) -> None:
    real = Path.unlink

    def _unlink(self, *a, **k):
        if self.name == BUILDING_NAME:
            raise PermissionError(errno.EACCES, "in use")
        return real(self, *a, **k)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Path, "unlink", _unlink)
        with pytest.raises(PermissionError):
            _backup(base, base / "dest", base / "corpus.db")
    shutil.copytree(base / "dest", base / "before", ignore=shutil.ignore_patterns(BUILDING_NAME))


@HARMS
@LOGS
@pytest.mark.parametrize("then", ["cancel", "a run that stops at once, then cancel"])
def test_a_finished_backup_beside_its_log_is_left_as_it_was(finished_with_its_log, tmp_path, harm, log_of, then):
    dest, before = finished_with_its_log
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    harm(dest)
    now = _files(dest)[MANIFEST_NAME]
    if then != "cancel":
        with pytest.raises(VolumeStopped):
            _backup(tmp_path, dest, tmp_path / "corpus.db", should_stop=_interrupt_after(0))
    cleanup_cancelled_build(dest)
    after = _files(dest)
    assert after.pop(MANIFEST_NAME) == now
    after.pop(BUILDING_NAME, None)
    assert after == {n: b for n, b in before.items() if n != MANIFEST_NAME}


@LOGS
def test_a_backup_that_lost_its_manifest_is_left_as_it_was(earlier, log_of):
    dest, before = earlier
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    (dest / MANIFEST_NAME).unlink()
    cleanup_cancelled_build(dest)
    after = _files(dest)
    assert {n: after.get(n) for n in before if n != MANIFEST_NAME} == {n: b for n, b in before.items() if n != MANIFEST_NAME}


def test_an_earlier_versions_log_that_names_too_little_removes_nothing(tmp_path, corpus):
    dest = tmp_path / "dest"
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(6))
    _as_an_earlier_version(dest, "0.7.0")
    log = _log(dest)
    for named, left in ((len(log["volumes"]) - 1, True), (len(log["volumes"]), False)):
        (dest / BUILDING_NAME).write_text(json.dumps({**log, "volumes": log["volumes"][:named]}), encoding="utf-8")
        before = set(_files(dest))
        cleanup_cancelled_build(dest)
        assert set(_files(dest)) == (before if left else set())


def _no_parity(m) -> None:
    import src.backup.parity as parity

    m.setattr(parity, "parity_available", lambda: False)


@pytest.mark.parametrize("version", ["0.7.0", "0.5.0"])
@pytest.mark.parametrize("then", ["its log stayed", "a refresh that did not finish"])
def test_a_backup_without_parity_that_lost_its_manifest_is_left_as_it_was(tmp_path, corpus, monkeypatch, version, then):
    dest = tmp_path / "dest"
    with monkeypatch.context() as m:
        _no_parity(m)
        if then == "its log stayed":
            real = Path.unlink
            m.setattr(Path, "unlink", lambda p, *a, **k: _refuse() if p.name == BUILDING_NAME else real(p, *a, **k))
            with pytest.raises(PermissionError):
                _backup(tmp_path, dest, corpus)
        else:
            _backup(tmp_path, dest, corpus)
            m.setattr(sb, "_build_envelope", lambda *a, **k: _refuse())
            with pytest.raises(PermissionError):
                _backup(tmp_path, dest, corpus)
    _as_an_earlier_version(dest, version)
    lost = (dest / MANIFEST_NAME).read_bytes()
    (dest / MANIFEST_NAME).unlink()
    before = _files(dest)
    assert cleanup_cancelled_build(dest) == 0
    assert _files(dest) == before, "the log stays too: another cancel may be able to tell"
    (dest / MANIFEST_NAME).write_bytes(lost)
    assert verify_stream_backup(dest, "pw")["ok"] is True


def _refuse():
    raise PermissionError(errno.EACCES, "in use")


@LOGS
def test_a_first_backup_stopped_twice_vanishes_and_other_files_stay(tmp_path, corpus, log_of):
    dest = tmp_path / "dest"
    dest.mkdir()
    others = {"vol-0123456789ab-00000-abcdef.ooenc": b"another set's", "par-00001.oopar": b"p", "notes.txt": b"n",
              "vol-0123456789ab-00000-fedcba.ooenc.oopart": b"t"}
    if log_of != "this version":
        # with no record, a parity file or a volume the log does not name says that a finished backup may be there
        del others["par-00001.oopar"], others["vol-0123456789ab-00000-abcdef.ooenc"]
    for name, data in others.items():
        (dest / name).write_bytes(data)
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(2))
    if log_of != "this version":
        _as_an_earlier_version(dest, log_of)
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(5))
    assert len(_log(dest)["written_tokens"]) == 2
    assert cleanup_cancelled_build(dest) >= 4
    assert _files(dest) == others


def test_a_stop_in_the_middle_of_a_first_volume_leaves_nothing_behind(tmp_path, corpus, monkeypatch):
    dest = tmp_path / "dest"

    def _dies(fh, tmp, *a, **k):
        Path(tmp).write_bytes(b"half a volume")
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(sb, "encrypt_stream_to_hashed", _dies)
        with pytest.raises(KeyboardInterrupt):
            _backup(tmp_path, dest, corpus)
    assert [n for n in _files(dest) if n.endswith(".oopart")]
    assert cleanup_cancelled_build(dest) == 1
    assert _files(dest) == {}


def test_a_resume_that_stops_at_once_keeps_the_earlier_list(tmp_path, corpus, monkeypatch):
    """The mark is recorded before the first write without losing the volumes the previous run had listed."""
    dest = tmp_path / "dest"
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(3))
    listed = _log(dest)["volumes"]
    first = _log(dest)["written_tokens"]

    def _dies(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(sb, "encrypt_stream_to_hashed", _dies)
        m.setattr(sb, "_digest_matches", lambda *a, **k: False)  # nothing of it can be reused
        with pytest.raises(KeyboardInterrupt):
            _backup(tmp_path, dest, corpus)
    log = _log(dest)
    assert log["volumes"] == listed and log["written_tokens"][:1] == first and len(log["written_tokens"]) == 2


def test_only_marks_of_the_shape_a_run_makes_are_followed(earlier):
    dest, before = earlier
    log = _log(dest)
    log["written_tokens"] = [".*", "[0-9a-f]{6}", "", None, 7, "ABCDEF"]
    (dest / BUILDING_NAME).write_text(json.dumps(log), encoding="utf-8")
    now = set(_files(dest))
    assert cleanup_cancelled_build(dest) == 0
    assert set(_files(dest)) == now - {BUILDING_NAME}


def test_a_folder_with_no_log_is_left_alone(tmp_path):
    assert cleanup_cancelled_build(tmp_path / "missing") == 0
    (tmp_path / "vol-0123456789ab-00000-abcdef.ooenc").write_bytes(b"x")
    assert cleanup_cancelled_build(tmp_path) == 0
    assert list(_files(tmp_path)) == ["vol-0123456789ab-00000-abcdef.ooenc"]


def _parity_fails(monkeypatch) -> None:
    """The parity step stops after its files are in place, before the backup is finished."""
    import src.backup.parity as parity

    real = parity.write_parity

    def _write(*a, **k):
        real(*a, **k)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(parity, "write_parity", _write)


@pytest.mark.parametrize("runs", [1, 2])
def test_a_first_backup_that_fails_after_its_parity_files_vanishes(tmp_path, corpus, monkeypatch, runs):
    pytest.importorskip("numpy")
    dest = tmp_path / "dest"
    with monkeypatch.context() as m:
        _parity_fails(m)
        for _ in range(runs):
            with pytest.raises(OSError):
                _backup(tmp_path, dest, corpus)
    assert [n for n in _files(dest) if n.endswith(".oopar")]
    cleanup_cancelled_build(dest)
    assert _files(dest) == {}


def test_a_failed_refresh_removes_only_the_parity_files_it_added(tmp_path, corpus, monkeypatch):
    pytest.importorskip("numpy")
    dest = tmp_path / "dest"
    _backup(tmp_path, dest, corpus)
    before = _files(dest)
    with monkeypatch.context() as m:
        _parity_fails(m)
        with pytest.raises(OSError):
            _backup(tmp_path, dest, corpus, parity_fraction=0.3)
    assert len([n for n in _files(dest) if n.endswith(".oopar")]) > len([n for n in before if n.endswith(".oopar")])
    with monkeypatch.context() as m:
        _io_error_on(m, MANIFEST_NAME)
        cleanup_cancelled_build(dest)
    assert set(_files(dest)) == set(before)


def test_the_names_recorded_are_the_names_the_parity_step_writes(tmp_path, corpus):
    pytest.importorskip("numpy")
    from src.backup.parity import names_to_write

    dest = tmp_path / "dest"
    _backup(tmp_path, dest, corpus, parity_fraction=0.2)
    m = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    names = [v["name"] for v in m["parity"]["volumes"]]
    assert names_to_write(len(m["volumes"]), 0.2) == [*names, *(n + ".oopart" for n in names)]


@pytest.mark.parametrize("resumed", [False, True])
def test_a_first_backup_whose_list_could_not_be_written_vanishes(tmp_path, corpus, monkeypatch, resumed):
    dest = tmp_path / "dest"
    real = sb._write_json_atomic

    def _write(path, payload):
        if path.name == MANIFEST_NAME:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, payload)

    with monkeypatch.context() as m:
        m.setattr(sb, "_write_json_atomic", _write)
        with pytest.raises(OSError):
            _backup(tmp_path, dest, corpus)
    if resumed:
        with pytest.raises(VolumeStopped):
            _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(1))
    assert cleanup_cancelled_build(dest) > 0
    assert _files(dest) == {}


def test_a_list_that_did_get_written_is_never_taken_for_an_unfinished_one(tmp_path, corpus, monkeypatch):
    """The write fails after the finished list is in place: the volumes are the backup's."""
    dest = tmp_path / "dest"
    real = sb._write_json_atomic

    def _write(path, payload):
        real(path, payload)
        if path.name == MANIFEST_NAME:
            raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as m:
        m.setattr(sb, "_write_json_atomic", _write)
        with pytest.raises(OSError):
            _backup(tmp_path, dest, corpus)
    assert _log(dest)["finalizing"] is True
    before = _files(dest)
    with monkeypatch.context() as m:
        _io_error_on(m, MANIFEST_NAME)
        assert cleanup_cancelled_build(dest) == 0
    assert _files(dest) == before


def test_a_volume_that_cannot_be_removed_now_is_removed_by_the_next_cancel(tmp_path, corpus, monkeypatch):
    dest = tmp_path / "dest"
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(4))
    real = os.unlink
    kept = []

    def _unlink(path, *a, **k):
        if str(path).endswith(".ooenc") and not kept:
            kept.append(path)
            raise PermissionError(errno.EACCES, "in use")
        return real(path, *a, **k)

    with monkeypatch.context() as m:
        scope_os(m, sb, unlink=_unlink)
        cleanup_cancelled_build(dest)
    assert set(_files(dest)) == {Path(kept[0]).name, BUILDING_NAME}
    assert cleanup_cancelled_build(dest) == 1
    assert _files(dest) == {}


def test_a_log_is_written_again_with_the_fields_of_a_build_only(tmp_path, corpus, monkeypatch):
    dest = tmp_path / "dest"
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(3))
    log = _log(dest)
    odd = {**log["volumes"][0], "member": "\ud800"}
    (dest / BUILDING_NAME).write_text(
        json.dumps({**log, "extra": [[[["x"]]]], "key_check": "\ud800", "chunk_size": "\ud800",
                    "volumes": [*({**v, "more": [[]]} for v in log["volumes"]), odd]}), encoding="utf-8")

    def _dies(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(sb, "encrypt_stream_to_hashed", _dies)
        with pytest.raises(KeyboardInterrupt):
            _backup(tmp_path, dest, corpus)
    now = _log(dest)
    assert set(now) == set(log) and now["volumes"] == log["volumes"]
    assert now["key_check"] == "" and now["chunk_size"] is None and len(now["written_tokens"]) == 2


def test_a_record_longer_than_any_build_writes_is_not_followed(earlier):
    dest, before = earlier
    log = _log(dest)
    own = log["written_tokens"][0]
    log["written_tokens"] = [own, *(f"{n:06x}" for n in range(sb._MOST_TOKENS))]
    log["written_parity"] = ["par-00001.oopar"] * 5 + [f"par-{n:05d}.oopar" for n in range(sb._MOST_PARITY_FILES + 1)]
    (dest / BUILDING_NAME).write_text(json.dumps(log), encoding="utf-8")
    now = set(_files(dest))
    assert cleanup_cancelled_build(dest) == 0 and set(_files(dest)) == now - {BUILDING_NAME}
    assert sb._written_parity({"written_parity": ["par-00001.oopar"] * 5}) == ["par-00001.oopar"]


def test_a_folder_under_a_volumes_name_is_left_alone(earlier):
    dest, before = earlier
    odd = f"vol-0123456789ab-00000-{_log(dest)['written_tokens'][0]}.ooenc"
    (dest / odd).mkdir()
    cleanup_cancelled_build(dest)
    (dest / odd).rmdir()
    assert _files(dest) == before


def test_a_refresh_that_went_on_from_a_run_stopped_at_the_very_end_leaves_nothing(earlier, tmp_path, monkeypatch):
    """The run before was stopped as it wrote the finished list, beside an earlier backup: its files are still the build's."""
    dest, before = earlier
    corpus = tmp_path / "corpus.db"
    real = sb._write_json_atomic

    def _write(path, payload):
        if path.name == MANIFEST_NAME:
            raise KeyboardInterrupt
        real(path, payload)

    with monkeypatch.context() as m:
        m.setattr(sb, "_write_json_atomic", _write)
        m.setattr(sb._EmitState, "unfinished_if_not_placed", lambda self: contextlib.nullcontext())  # a kill runs nothing
        with pytest.raises(KeyboardInterrupt):
            _backup(tmp_path, dest, corpus)
    assert _log(dest)["finalizing"] is True
    _change(corpus, 7)
    with pytest.raises(VolumeStopped):
        _backup(tmp_path, dest, corpus, should_stop=_interrupt_after(3))
    assert len(_log(dest)["written_tokens"]) > 1
    cleanup_cancelled_build(dest)
    after = _files(dest)
    assert set(after) == set(before) and after[MANIFEST_NAME] == before[MANIFEST_NAME]


def test_a_drive_that_goes_away_during_the_clean_up_ends_it_quietly(earlier, monkeypatch, caplog):
    dest, _before = earlier
    now = _files(dest)

    def _gone(path="."):
        raise OSError(errno.EIO, "Input/output error", str(path))

    with monkeypatch.context() as m:
        scope_os(m, sb, listdir=_gone)
        assert cleanup_cancelled_build(dest) == 0
    assert _files(dest) == now
    assert "could not be listed (OSError)" in caplog.text and str(dest) not in caplog.text


def test_no_parity_name_is_recorded_when_there_are_too_many_volumes():
    from src.backup.parity import names_to_write

    assert names_to_write(5, 1e3) == [] and names_to_write(254, 0.1) == []


def test_a_finishing_log_with_no_mark_hands_nothing_on(finished_with_its_log):
    dest, before = finished_with_its_log
    parity = sorted(n for n in before if n.endswith(".oopar"))
    (dest / BUILDING_NAME).write_text(json.dumps({**_log(dest), "written_tokens": [], "written_parity": parity}), encoding="utf-8")
    assert sb._carried_record(dest) == ([], [])
