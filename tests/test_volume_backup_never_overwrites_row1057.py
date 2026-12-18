"""Row 1057 (R1027): a volume backup started from POST /api/backup/v2/volumes/start never removes or writes over a backup.

The route wrote into the folder it was given, and the volume engine reuses and then garbage-collects what a finished set left
there, so pointing it at a folder that held an earlier backup replaced that backup. The manual promises an existing folder is
never written into. Now a folder that holds anything gets the new backup in a fresh dated subfolder (the export's own naming);
a new or empty folder, or this app's own unfinished build, is written in place.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.api import backup_v2
from src.backup.export_folder import allocate_export_folder, is_export_folder_name
from src.backup.stream_backup import _BUILDING_KIND, BUILDING_NAME
from src.backup.volumes import MANIFEST_NAME


def test_a_folder_holding_a_finished_backup_gets_a_fresh_subfolder_and_is_not_touched(tmp_path):
    (tmp_path / MANIFEST_NAME).write_text('{"earlier": true}', encoding="utf-8")
    (tmp_path / "vol-00001.oovol").write_bytes(b"earlier volume")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    target = Path(backup_v2._volume_backup_target(str(tmp_path))[0])
    assert target.parent == tmp_path and is_export_folder_name(target.name)
    assert target.is_dir() and not any(target.iterdir())
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p != target}
    assert after == before


def test_a_folder_holding_anything_else_gets_a_fresh_subfolder(tmp_path):
    (tmp_path / "notes.txt").write_text("mine", encoding="utf-8")
    target = Path(backup_v2._volume_backup_target(str(tmp_path))[0])
    assert target.parent == tmp_path and is_export_folder_name(target.name)
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "mine"


def test_two_starts_in_one_minute_never_share_a_folder(tmp_path):
    (tmp_path / "x").write_text("x", encoding="utf-8")
    a = backup_v2._volume_backup_target(str(tmp_path))[0]
    b = backup_v2._volume_backup_target(str(tmp_path))[0]
    assert a != b


@pytest.mark.parametrize("state", ["missing", "empty", "unfinished"])
def test_a_new_or_empty_folder_or_our_unfinished_build_is_written_in_place(tmp_path, state):
    dest = tmp_path / "dest"
    if state != "missing":
        dest.mkdir()
    if state == "unfinished":
        (dest / BUILDING_NAME).write_text(json.dumps({"kind": _BUILDING_KIND, "volumes": []}), encoding="utf-8")
        (dest / _vol(1)).write_bytes(b"partial")
        (dest / "vol-00002.ooenc.oopart").write_bytes(b"part")
    assert backup_v2._volume_backup_target(str(dest))[0] == str(dest)
    assert dest.is_dir()


@pytest.mark.parametrize(
    "extra",
    ["notes.txt", "vol-00001.oovol", None],
)
def test_a_stale_building_log_beside_anything_a_build_does_not_write_is_not_resumed(tmp_path, extra):
    """A folder that lost its volumes.json but keeps other files, or a log that is not this app's building log: a resume there
    would collect the old volumes as orphans, so the new backup goes in a fresh subfolder."""
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "vol-00001.ooenc").write_bytes(b"finished volume")
    if extra is None:
        (dest / BUILDING_NAME).write_text("{}", encoding="utf-8")  # not a building log
    else:
        (dest / BUILDING_NAME).write_text(json.dumps({"kind": _BUILDING_KIND}), encoding="utf-8")
        (dest / extra).write_bytes(b"x")
    target, made = backup_v2._volume_backup_target(str(dest))
    assert Path(target).parent == dest and made[0] == Path(target)


def test_a_folder_another_program_makes_meanwhile_is_not_taken_as_new(monkeypatch, tmp_path):
    dest = tmp_path / "dest"
    real_mkdir = Path.mkdir

    raced: list[int] = []

    def racing_mkdir(self, *a, **k):
        if self == dest and not raced:
            raced.append(1)
            real_mkdir(self)
            (self / "theirs.txt").write_text("theirs", encoding="utf-8")
            raise FileExistsError(str(self))
        return real_mkdir(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    target, _ = backup_v2._volume_backup_target(str(dest))
    assert Path(target).parent == dest
    assert (dest / "theirs.txt").read_text(encoding="utf-8") == "theirs"


def test_a_refused_start_removes_the_folder_it_made(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    (tmp_path / "x").write_text("x", encoding="utf-8")

    class _Busy:
        def start_backup(self, dest, passphrase, **kw):
            raise RuntimeError("a volume job is already running")

    monkeypatch.setattr("src.backup.volume_job.get_volume_manager", lambda: _Busy())
    app = FastAPI()
    app.include_router(backup_v2.router)
    r = TestClient(app).post("/api/backup/v2/volumes/start", json={"dest": str(tmp_path), "passphrase": "x" * 12})
    assert r.status_code == 409
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x"]


def test_an_unfinished_build_beside_a_finished_backup_does_not_reach_it(tmp_path):
    """An interrupted run over an earlier set: the earlier manifest is there, so the new backup goes elsewhere."""
    (tmp_path / MANIFEST_NAME).write_text("{}", encoding="utf-8")
    (tmp_path / BUILDING_NAME).write_text("{}", encoding="utf-8")
    target = Path(backup_v2._volume_backup_target(str(tmp_path))[0])
    assert target != tmp_path and target.parent == tmp_path


def test_the_route_starts_the_backup_in_the_target(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    (tmp_path / MANIFEST_NAME).write_text("{}", encoding="utf-8")
    seen: list[str] = []

    class _Mgr:
        def start_backup(self, dest, passphrase, **kw):
            seen.append(dest)
            return {"state": "running", "dest": dest}

    monkeypatch.setattr("src.backup.volume_job.get_volume_manager", lambda: _Mgr())
    app = FastAPI()
    app.include_router(backup_v2.router)
    r = TestClient(app).post("/api/backup/v2/volumes/start", json={"dest": str(tmp_path), "passphrase": "x" * 12})
    assert r.status_code == 200, r.text
    assert Path(seen[0]).parent == tmp_path and is_export_folder_name(Path(seen[0]).name)


def test_the_manual_names_the_dated_subfolder_for_the_script_route():
    # Row 1056 removed the volume-set panel; the route answers scripts, and the manual says where it writes.
    manual = (Path(__file__).resolve().parents[1] / "docs/USER_MANUAL.md").read_text(encoding="utf-8")
    assert "`GET /volumes/status` names the folder written" in manual


def test_a_dated_export_folder_from_the_export_folder_route_gets_its_volumes_in_place(tmp_path):
    """POST /api/backup/export-folder makes ONE folder per export and writes its request record there; the volumes phase runs
    first, so the volumes belong beside the record, not in a folder nested inside."""
    from src.backup.export_folder import REQUEST_NAME

    d = allocate_export_folder(tmp_path)
    (d / REQUEST_NAME).write_text("{}", encoding="utf-8")
    assert backup_v2._volume_backup_target(str(d)) == (str(d), None)
    (d / "dumps").mkdir()  # anything else there is an earlier export's: a fresh one (final Opus read)
    assert Path(backup_v2._volume_backup_target(str(d))[0]).parent == d


def test_a_dated_export_folder_with_a_finished_set_still_gets_a_fresh_one(tmp_path):
    d = allocate_export_folder(tmp_path)
    (d / MANIFEST_NAME).write_text("{}", encoding="utf-8")
    (d / "vol-00001.ooenc").write_bytes(b"finished")
    target, made = backup_v2._volume_backup_target(str(d))
    assert Path(target).parent == d and made[0] == Path(target)


def test_a_refused_start_removes_only_the_very_folder_it_made(tmp_path):
    """R1043: removal on refusal is checked by device and file number, never by name: a folder put at the name since is kept."""
    dest = tmp_path / "new"
    target, made = backup_v2._volume_backup_target(str(dest))
    assert target == str(dest) and made is not None and made[0] == dest
    dest.rename(tmp_path / "moved")  # the folder this call made lives on under another name
    dest.mkdir()  # another folder at the same name: a different file number while the first still exists
    backup_v2._remove_if_still_empty(made)
    assert dest.is_dir(), "not the folder this call made"
    backup_v2._remove_if_still_empty(backup_v2._made_here(dest))
    assert not dest.exists()


def test_a_link_at_the_folder_this_call_made_is_never_followed(tmp_path):
    dest = tmp_path / "new"
    _target, made = backup_v2._volume_backup_target(str(dest))
    dest.rmdir()
    other = tmp_path / "other"
    other.mkdir()
    try:
        dest.symlink_to(other, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    backup_v2._remove_if_still_empty(made)
    assert other.is_dir() and dest.is_symlink()


def _stale_log(dest: Path, names: list[str]) -> None:
    (dest / BUILDING_NAME).write_text(
        json.dumps({"kind": _BUILDING_KIND, "volumes": [{"name": n} for n in names]}), encoding="utf-8"
    )


@pytest.mark.parametrize("export_folder", [False, True])
def test_a_finished_set_that_lost_its_manifest_beside_a_stale_log_is_never_resumed(tmp_path, export_folder):
    """R1043 (final-delta read B): a stale building log naming fewer volumes than the folder holds marks a finished set whose
    volumes.json was lost; resuming there would collect its volumes as orphans, so the backup goes to a fresh subfolder."""
    dest = tmp_path / ("202612160500_OpenOmniscience_Backup" if export_folder else "dest")
    dest.mkdir()
    if export_folder:
        from src.backup.export_folder import REQUEST_NAME

        (dest / REQUEST_NAME).write_text("{}", encoding="utf-8")
    for n in ("vol-00001.ooenc", "vol-00002.ooenc", "vol-00003.ooenc", "vol-00004.ooenc"):
        (dest / n).write_bytes(n.encode())
    _stale_log(dest, ["vol-00001.ooenc", "vol-00002.ooenc"])
    before = {p.name: p.read_bytes() for p in dest.iterdir()}
    target = Path(backup_v2._volume_backup_target(str(dest))[0])
    assert target.parent == dest and is_export_folder_name(target.name)
    assert {p.name: p.read_bytes() for p in dest.iterdir() if p != target} == before


def test_a_parity_file_means_a_finished_set_and_is_never_resumed(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "vol-00001.ooenc").write_bytes(b"v")
    (dest / "par-00001.oopar").write_bytes(b"p")
    _stale_log(dest, ["vol-00001.ooenc"])
    assert Path(backup_v2._volume_backup_target(str(dest))[0]).parent == dest


def _vol(i: int) -> str:
    return f"vol-0123456789ab-{i:05d}-a1b2c3.ooenc"


def test_our_build_stopped_between_placing_a_volume_and_logging_it_is_resumed(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    for i in (1, 2, 3):
        (dest / _vol(i)).write_bytes(b"v")
    (dest / (_vol(4) + ".oopart")).write_bytes(b"part")
    _stale_log(dest, [_vol(1), _vol(2)])
    assert backup_v2._volume_backup_target(str(dest))[0] == str(dest)


@pytest.mark.parametrize(
    "log",
    [
        {"kind": _BUILDING_KIND, "volumes": [{"name": _vol(1)}], "finalizing": True},  # left as its set was finished
        {"kind": _BUILDING_KIND},  # names no volumes at all: no build of this app writes that
        {"kind": _BUILDING_KIND, "volumes": [{"name": [1]}]},  # a malformed name: a fresh folder, never a 500
    ],
)
def test_a_log_no_unfinished_build_leaves_is_never_resumed(tmp_path, log):
    """R1043 (security read on ccd433ea9): a set built without parity has no .oopar to give it away, so a log written as the
    set was being finished, or one no build writes, sends the backup to a fresh subfolder and the volumes stay."""
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / _vol(1)).write_bytes(b"finished")
    (dest / BUILDING_NAME).write_text(json.dumps(log), encoding="utf-8")
    target = Path(backup_v2._volume_backup_target(str(dest))[0])
    assert target.parent == dest and (dest / _vol(1)).read_bytes() == b"finished"


def test_an_unlogged_file_not_named_as_our_volume_is_never_taken(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / _vol(1)).write_bytes(b"v")
    (dest / "foreign.ooenc").write_bytes(b"theirs")
    _stale_log(dest, [_vol(1)])
    assert Path(backup_v2._volume_backup_target(str(dest))[0]).parent == dest


@pytest.mark.parametrize("left", ["BACKUP_SUMMARY.md", "copied-data.bin"])
def test_an_older_finished_export_folder_gets_a_fresh_one(tmp_path, left):
    """Final Opus read: a dated export folder that holds anything beside its request record (its summary, copied data) is an
    earlier export, never this one's: written in place, its summary would be rewritten."""
    from src.backup.export_folder import REQUEST_NAME

    d = allocate_export_folder(tmp_path)
    (d / REQUEST_NAME).write_text("{}", encoding="utf-8")
    (d / left).write_text("earlier", encoding="utf-8")
    target = Path(backup_v2._volume_backup_target(str(d))[0])
    assert target.parent == d and is_export_folder_name(target.name)
    assert (d / left).read_text(encoding="utf-8") == "earlier"


def test_a_dated_export_folder_with_its_own_unfinished_build_is_resumed(tmp_path):
    from src.backup.export_folder import REQUEST_NAME

    d = allocate_export_folder(tmp_path)
    (d / REQUEST_NAME).write_text("{}", encoding="utf-8")
    (d / _vol(1)).write_bytes(b"v")
    _stale_log(d, [_vol(1)])
    assert backup_v2._volume_backup_target(str(d))[0] == str(d)


def test_a_finished_build_marks_its_log_before_writing_the_manifest(tmp_path, monkeypatch):
    """The marker that keeps a log left by a stop between the manifest and the log's removal from reading as unfinished."""
    import sqlite3

    from src.backup import stream_backup as sb

    db = tmp_path / "c.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE a(x TEXT)")
    con.executemany("INSERT INTO a VALUES(?)", [("y" * 3000,)] * 50)
    con.commit()
    con.close()
    seen: list[tuple[str, object]] = []
    real = sb._write_json_atomic

    def spy(path, payload):
        seen.append((Path(path).name, payload.get("finalizing") if isinstance(payload, dict) else None))
        return real(path, payload)

    monkeypatch.setattr(sb, "_write_json_atomic", spy)
    out = tmp_path / "out"
    sb.write_stream_backup(
        out,
        "pw",
        corpus_source=sb.CorpusSource(path=db, member_name="corpus.db", encrypted=False, freeze=sb._no_freeze),
        side_members=[],
        volume_size=64 * 1024,
    )
    names = [n for n, _ in seen]
    m = names.index(MANIFEST_NAME)
    assert seen[m - 1] == (BUILDING_NAME, True)
    assert not (out / BUILDING_NAME).exists()
