"""Row 1331: an export never writes the signing key, the annotations or another small private file in clear on the backup drive.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

They were staged beside the volumes, in the form the data folder holds them. A killed export left them there and no later start or
export looked for them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from src.backup import stream_backup as sb
from tests.test_stream_backup import VOL, _make_corpus, _src

KEY = b"-----BEGIN PRIVATE KEY-----"
NOTE = b"PRIVATE NOTE"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "keys").mkdir(parents=True)
    (data / "annotations").mkdir()
    (data / "annotations" / "mine.json").write_bytes(b'{"n": "' + NOTE + b'"}')
    (data / "app_settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr(sb, "data_dir", lambda: data)
    return data


def _export(tmp_path, dest, **kw):
    corpus = tmp_path / "corpus.db"
    if not corpus.exists():
        _make_corpus(corpus, 20)
    return sb.write_stream_backup(dest, "pw", corpus_source=_src(corpus), volume_size=VOL, **kw)


def _clear_text_on(drive):
    return [p for p in drive.rglob("*") if p.is_file() and (KEY in p.read_bytes() or NOTE in p.read_bytes() or p.suffix == ".pem")]


def _dead(folder, **change):
    """A build folder left by an export of this computer whose process is gone."""
    folder.mkdir(parents=True)
    child = "import json; from src.safety.process_owner import owner_record; print(json.dumps(owner_record()))"
    rec = json.loads(subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, check=True).stdout)
    rec["machine"] = "0123456789abcdef"  # the tests give this computer a tag, also where the system keeps none
    rec.update(change)
    (folder / ".owner.json").write_text(json.dumps(rec), encoding="utf-8")
    (folder / "evidence.pem").write_bytes(KEY)
    return folder


@pytest.fixture()
def tagged(monkeypatch):
    monkeypatch.setattr(sb, "_machine_tag", lambda: "0123456789abcdef")


def test_no_private_file_is_ever_on_the_drive_and_both_folders_go(home, tmp_path, monkeypatch):
    dest, real, seen, members = tmp_path / "drive" / "b", sb._emit_member, [], []

    def spy(st, mf):
        members.append(mf.name)
        seen.extend(_clear_text_on(dest))
        if mf.role in ("keys", "annotations", "state", "manifest"):
            assert home in mf.path.parents and mf.path.is_file()
        return real(st, mf)

    monkeypatch.setattr(sb, "_emit_member", spy)
    out = _export(tmp_path, dest)
    assert seen == [] == _clear_text_on(dest)
    assert {"keys/evidence_ed25519.pem", "annotations/mine.json", "app_settings.json", "manifest.json"} <= set(members)
    assert out["leftover_build_folders"] == []
    assert not list(home.glob(".bak-build-*")) and not list(dest.glob(".bak-build-*"))
    staged = sb.read_stream_backup(dest, "pw")
    assert NOTE in (staged.staging_dir / "annotations" / "mine.json").read_bytes()


@pytest.mark.parametrize("error", [sb.VolumeStopped("stopped"), OSError(28, "No space left on device"), KeyboardInterrupt()])
def test_a_stopped_or_failed_export_leaves_neither_folder(home, tmp_path, monkeypatch, error):
    def fail(st, mf):
        raise error

    monkeypatch.setattr(sb, "_emit_member", fail)
    with pytest.raises(type(error)):
        _export(tmp_path, tmp_path / "drive")
    assert not list(home.glob(".bak-build-*")) and not list((tmp_path / "drive").glob(".bak-build-*"))


def test_a_killed_export_is_cleaned_at_the_next_start(home, tmp_path):
    dest, corpus = tmp_path / "drive" / "b", tmp_path / "corpus.db"
    _make_corpus(corpus, 20)
    child = (
        "import os, pathlib, sys\n"
        "from src.backup import stream_backup as sb\n"
        "from tests.test_stream_backup import _src\n"
        "sb._emit_member = lambda st, mf: os._exit(9)\n"
        "sb.write_stream_backup(pathlib.Path(sys.argv[1]), 'pw', corpus_source=_src(pathlib.Path(sys.argv[2])))\n"
    )
    r = subprocess.run([sys.executable, "-c", child, str(dest), str(corpus)], env={**os.environ, "OO_DATA_DIR": str(home)}, capture_output=True, text=True)
    assert r.returncode == 9, r.stderr[-800:]
    assert list(dest.glob(".bak-build-*")) and _clear_text_on(dest) == []
    assert list(home.glob(".bak-build-*/keys/*.pem"))  # where the key is already
    assert sb.sweep_stale_backup_temps(home) == 1 and not list(home.glob(".bak-build-*"))
    assert sb.sweep_remembered_destinations() == 1 and not list(dest.glob(".bak-build-*"))


def test_the_next_export_removes_what_an_older_version_left_beside_it(home, tmp_path, tagged):
    drive = tmp_path / "drive"
    old = _dead(drive / "202601010101_OpenOmniscience_Backup" / ".bak-build-0123456789ab")
    volume = old.parent / "vol-x-00001.ooenc"
    volume.write_bytes(b"v")
    out = _export(tmp_path, drive / "202612240101_OpenOmniscience_Backup")
    assert not old.exists() and volume.exists() and out["leftover_build_folders"] == []


def test_what_is_not_provably_ours_stays_and_is_named(home, tmp_path, tagged):
    drive = tmp_path / "drive"
    a = drive / "202601010101_OpenOmniscience_Backup"
    other = _dead(a / ".bak-build-other", host="another-computer", machine="feedfeedfeedfeed")
    untagged = _dead(a / ".bak-build-untagged", machine=None)
    unmarked = a / ".bak-build-unmarked"
    unmarked.mkdir()
    live = _dead(a / ".bak-build-live")
    elsewhere = _dead(drive / "My photos" / ".bak-build-x")  # not an export's folder: not looked at
    named = {str(other), str(untagged), str(unmarked)}
    if os.name != "nt":
        target = _dead(tmp_path / "target")
        (a / ".bak-build-link").symlink_to(target, target_is_directory=True)
        (drive / "202602020202_OpenOmniscience_Backup").symlink_to(target.parent, target_is_directory=True)
        named.add(str(a / ".bak-build-link"))
    with sb.active_staging(live):
        out = _export(tmp_path, drive / "202612240101_OpenOmniscience_Backup")
    assert set(out["leftover_build_folders"]) == named
    assert all(p.exists() for p in (other, untagged, unmarked, live, elsewhere)) and (os.name == "nt" or (target / "evidence.pem").exists())


def test_an_export_that_made_no_dated_folder_looks_at_no_neighbour(tmp_path, tagged):
    left = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    assert sb.sweep_neighbour_exports(tmp_path / "my-backup") == [] and left.exists()


def test_the_room_is_checked_in_the_data_folder_before_anything_is_copied(home, tmp_path, monkeypatch):
    from src.backup.artifact import BackupSpaceError

    monkeypatch.setattr("src.backup.folder_backup.free_bytes", lambda p: 0 if home in p.parents else 10**12)
    with pytest.raises(BackupSpaceError):
        _export(tmp_path, tmp_path / "drive")
    assert not list(home.glob(".bak-build-*"))


def test_the_panic_wipe_covers_the_staging_folder(home):
    from src.safety.panic import panic_wipe

    left = home / ".bak-build-dead"
    (left / "keys").mkdir(parents=True)
    (left / "keys" / "evidence_ed25519.pem").write_bytes(KEY)
    panic_wipe(home, confirm=True)
    assert not (left / "keys" / "evidence_ed25519.pem").exists()


def test_the_summary_says_what_was_left_and_that_a_plain_library_was_copied():
    from src.backup.export_summary import render_summary_markdown

    text = render_summary_markdown({"encryption": {"corpus_encrypted": False, "note": "n"}, "leftover_build_folders": ["/m/x/.bak-build-1"]})
    assert "`/m/x/.bak-build-1`" in text and "temporary unencrypted copy" in text
    text = render_summary_markdown({"encryption": {"corpus_encrypted": True, "note": "n"}})
    assert "temporary unencrypted copy" not in text and "not deleted" not in text
