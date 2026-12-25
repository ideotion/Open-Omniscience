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
from tests.os_scope import scope_os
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
    rec.setdefault("boot_id", sb._process_owner.boot_id())
    rec.update(change)
    (folder / ".owner.json").write_text(json.dumps(rec), encoding="utf-8")
    (folder / "evidence.pem").write_bytes(KEY)
    return folder


@pytest.fixture()
def tagged(monkeypatch):
    monkeypatch.setattr(sb, "_machine_tag", lambda: "0123456789abcdef")
    if sb._process_owner.boot_id() is None:  # nor a boot id outside Linux
        monkeypatch.setattr(sb._process_owner, "boot_id", lambda: "this-boot")


def test_no_private_file_is_ever_on_the_drive_and_both_folders_go(home, tmp_path, monkeypatch):
    dest, real, seen, members = tmp_path / "drive" / "b", sb._emit_member, [], []

    def spy(st, mf):
        members.append(mf.name)
        seen.extend(_clear_text_on(dest))
        if mf.role in ("keys", "annotations", "state", "manifest"):
            assert home in mf.path.parents and mf.path.is_file()
            assert sb.is_active_staging(mf.path.parent) and all(sb.is_active_staging(p) for p in dest.glob(".bak-build-*"))
            if os.name != "nt":
                assert [p.stat().st_mode & 0o777 for p in (*home.glob(".bak-build-*"), *dest.glob(".bak-build-*"))] == [0o700, 0o700]
        if mf.role == "manifest":
            assert {p.stat().st_size for p in home.glob(".bak-build-*/keys/*")} == {0}  # each copy is emptied as soon as it is written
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
        target = _dead(tmp_path / "t" / "target")
        inside = _dead(target.parent / ".bak-build-in-a-linked-folder")
        (a / ".bak-build-link").symlink_to(target, target_is_directory=True)
        (drive / "202602020202_OpenOmniscience_Backup").symlink_to(target.parent, target_is_directory=True)
        named.add(str(a / ".bak-build-link"))
    with sb.active_staging(live):
        out = _export(tmp_path, drive / "202612240101_OpenOmniscience_Backup")
    assert set(out["leftover_build_folders"]) == named
    assert all(p.exists() for p in (other, untagged, unmarked, live, elsewhere)) and (os.name == "nt" or ((target / "evidence.pem").exists() and inside.exists()))


def test_a_live_export_of_another_process_is_neither_removed_nor_named(tmp_path, tagged, monkeypatch):
    p = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    monkeypatch.setattr(sb, "_owner_state", lambda _p: "alive")
    assert sb.sweep_neighbour_exports(tmp_path / "202612240101_OpenOmniscience_Backup") == [] and p.exists()


def test_a_leftover_of_another_boot_waits_until_nothing_in_it_changed_for_a_day(tmp_path, tagged, monkeypatch):
    """Two computers made from one disk image share the host name and the machine tag: only the boot tells them apart."""
    monkeypatch.setattr(sb, "_owner_state", lambda _p: "dead")
    p = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1", boot_id="another-boot")
    dest = tmp_path / "202612240101_OpenOmniscience_Backup"
    assert sb.sweep_neighbour_exports(dest) == [str(p)] and p.exists()
    for f in (*p.iterdir(), p):
        os.utime(f, (1_000_000_000, 1_000_000_000))
    assert sb.sweep_neighbour_exports(dest) == [] and not p.exists()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no numeric owners on this system")
def test_a_folder_that_shows_as_another_users_is_named(tmp_path, tagged, monkeypatch):
    p = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    me = os.getuid()
    scope_os(monkeypatch, sb, getuid=lambda: me + 1)
    assert sb.sweep_neighbour_exports(tmp_path / "202612240101_OpenOmniscience_Backup") == [str(p)] and p.exists()


def test_a_removal_that_fails_is_named(tmp_path, tagged, monkeypatch):
    p = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    monkeypatch.setattr(sb, "_remove_staging_tree", lambda _p: False)
    monkeypatch.setattr(sb, "_provably_our_leftover", lambda _p: True)
    assert sb.sweep_neighbour_exports(tmp_path / "202612240101_OpenOmniscience_Backup") == [str(p)]


@pytest.mark.parametrize("marker", ["[" * 200_000, '{"pid": 1e999, "started": 1}', '{"pid": 1, "started": 1' + "0" * 400 + "}", " " * 5000 + "{}", "[]", "pipe", "link"])
def test_an_odd_marker_is_no_marker_and_never_stops_an_export(home, tmp_path, tagged, marker):
    drive = tmp_path / "drive"
    odd = _dead(drive / "202601010101_OpenOmniscience_Backup" / ".bak-build-odd")
    (drive / "202601010101_OpenOmniscience_Backup_\u00b2").mkdir()  # a digit to str.isdigit, not to int
    m = odd / ".owner.json"
    if marker in ("pipe", "link"):
        if os.name == "nt":
            pytest.skip("no pipes in folders, and links need a right")
        m.rename(tmp_path / "real.json")
        os.mkfifo(m) if marker == "pipe" else m.symlink_to(tmp_path / "real.json")
    else:
        m.write_text(marker, encoding="utf-8")
    out = _export(tmp_path, drive / "202612240101_OpenOmniscience_Backup")
    assert out["leftover_build_folders"] == [str(odd)] and odd.exists()
    sb.remember_snapshot_destination(odd.parent)
    later = _dead(tmp_path / "later" / ".bak-build-1", machine=sb._process_owner.machine_tag())
    sb.remember_snapshot_destination(later.parent)
    assert sb.sweep_remembered_destinations() >= 0 and odd.exists()


def test_one_drive_that_cannot_be_swept_does_not_keep_the_next_from_it(home, tmp_path, monkeypatch):
    done, real = [], sb.sweep_stale_backup_temps
    for n in ("b", "a"):
        (tmp_path / n).mkdir()
        sb.remember_snapshot_destination(tmp_path / n)

    def sweep(root, **kw):
        done.append(root.name)
        if root.name == "a":
            raise RecursionError
        return real(root, **kw)

    monkeypatch.setattr(sb, "sweep_stale_backup_temps", sweep)
    sb.sweep_remembered_destinations()
    assert done == ["a", "b"]


def test_a_name_that_cannot_be_shown_is_escaped():
    from pathlib import Path

    shown = sb._shown_path(Path("/m/\udcff\n# `x`"))
    assert shown == f"{os.sep}m{os.sep}" + "\\xdcff\\x0a# \\x60x\\x60" and shown.encode("utf-8")


def test_a_stop_ends_the_look_at_the_neighbours(tmp_path, tagged):
    p = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    assert sb.sweep_neighbour_exports(tmp_path / "202612240101_OpenOmniscience_Backup", should_stop=lambda: True) == [] and p.exists()


def test_the_window_says_so_when_only_a_part_of_the_library_is_plain(home, monkeypatch):
    from src.backup import inventory
    from src.database.at_rest_state import SEGMENT_DIR
    from src.versioned import store

    monkeypatch.setattr(store, "_corpus_path", lambda: home / "corpus-in-use.db")
    (home / "corpus-in-use.db").write_bytes(b"\x8f" * 4096)
    assert inventory._library_encrypted() is True
    (home / SEGMENT_DIR).mkdir()
    (home / SEGMENT_DIR / "seg-1.db.old-1").write_bytes(b"SQLite format 3\0" + b"\0" * 4096)
    assert inventory._library_encrypted() is True  # a retired copy: no export carries it
    (home / SEGMENT_DIR / "seg-1.db").write_bytes(b"SQLite format 3\0" + b"\0" * 4096)
    assert inventory._library_encrypted() is False


def test_the_window_speaks_of_the_library_in_use(home, monkeypatch):
    """Not of an encrypted one left in the data folder while ``DATABASE_URL`` names another."""
    from src.backup import inventory
    from src.versioned import store

    left, used = home / "open_omniscience.db", home / "elsewhere.db"
    monkeypatch.setattr("src.paths.data_dir", lambda: home)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{used}")
    left.write_bytes(b"\x8f" * 4096)
    used.write_bytes(b"SQLite format 3\0" + b"\0" * 4096)
    assert store._corpus_is_encrypted() and inventory._library_encrypted() is False
    used.write_bytes(b"\x8f" * 4096)
    assert inventory._library_encrypted() is True


def test_a_private_copy_that_cannot_be_emptied_does_not_cost_the_export(home, tmp_path, monkeypatch):
    real = os.open

    def held(path, flags, *a, **kw):
        if ".bak-build-" in str(path) and flags & os.O_RDWR and str(path).endswith((".pem", ".json")):
            raise PermissionError(13, "in use")
        return real(path, flags, *a, **kw)

    scope_os(monkeypatch, sb, open=held)
    assert _export(tmp_path, tmp_path / "drive")["leftover_build_folders"] == []
    assert not list(home.glob(".bak-build-*"))


def _private(path):
    path.mkdir()
    st = os.lstat(path)
    return sb._PrivateFolder(path, (st.st_dev, st.st_ino))


def test_a_small_private_copy_is_overwritten_before_it_is_emptied(tmp_path, monkeypatch):
    folder, outside, wrote = _private(tmp_path / "p"), tmp_path / "o.pem", []
    key, big = folder.path / "k.pem", folder.path / "custody.db"
    key.write_bytes(KEY)
    big.write_bytes(b"x" * (1024 * 1024 + 1))
    outside.write_bytes(KEY)
    real = os.write
    scope_os(monkeypatch, sb, write=lambda fd, data: wrote.append(data) or real(fd, data))
    for p in (key, big, outside):
        folder.drop(p)
    assert wrote == [b"\0" * len(KEY)]
    assert key.read_bytes() == big.read_bytes() == b"" and outside.read_bytes() == KEY
    folder.remove()
    assert not folder.path.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right")
def test_the_clean_up_reaches_nothing_through_a_link_or_a_second_name(tmp_path):
    mine = tmp_path / "home"
    mine.mkdir()
    (mine / "k.pem").write_bytes(KEY)
    folder = _private(tmp_path / "p")
    (mine / "one-name.pem").write_bytes(KEY)
    (folder.path / "link.pem").symlink_to(mine / "one-name.pem")
    os.link(mine / "k.pem", folder.path / "second-name.pem")
    for p in list(folder.path.iterdir()):
        folder.drop(p)
    assert (mine / "k.pem").read_bytes() == KEY == (mine / "one-name.pem").read_bytes()
    (folder.path / "second-name.pem").unlink()
    folder.path.rename(tmp_path / "moved")  # the folder's own name swapped for a link to someone's files
    folder.path.symlink_to(mine, target_is_directory=True)
    folder.drop(folder.path / "k.pem")
    folder.remove()
    assert (mine / "k.pem").read_bytes() == KEY and folder.path.is_symlink()


def test_the_clean_up_leaves_another_folder_of_the_same_name_alone(tmp_path):
    folder = _private(tmp_path / "p")
    folder.path.rename(tmp_path / "moved")
    folder.path.mkdir()
    (folder.path / "k.pem").write_bytes(KEY)
    folder.drop(folder.path / "k.pem")
    folder.remove()
    assert (folder.path / "k.pem").read_bytes() == KEY


def test_what_a_stopped_export_still_held_is_emptied_before_the_folder_goes(tmp_path, monkeypatch):
    folder, dropped = _private(tmp_path / "p"), []
    (folder.path / "k.pem").write_bytes(KEY)
    monkeypatch.setattr(sb, "_remove_staging_tree", lambda p: dropped.append((p / "k.pem").read_bytes()))
    folder.remove()
    assert dropped == [b""]


def test_the_disk_space_sentence_is_one_the_page_translates(tmp_path, monkeypatch):
    """The page writes a server sentence in the person's language only when it has a pattern for it."""
    import re
    from pathlib import Path

    from src.backup.artifact import BackupSpaceError

    monkeypatch.setattr("src.backup.folder_backup.free_bytes", lambda p: 1000)
    with pytest.raises(BackupSpaceError) as e:
        sb._staging_room(tmp_path, 3 * 1024**3)
    js = (Path(__file__).parents[1] / "src/static/app-core.js").read_text(encoding="utf-8")
    size = re.search(r'const _OO_SIZE_RE = "(.+?)";', js).group(1).replace("\\\\", "\\")
    expr = re.search(r'\[new RegExp\(("Not enough free space on the disk of the app.+?)\), "data_disk"\]', js, re.S).group(1)
    pattern = "".join(size if part == "_OO_SIZE_RE" else part.strip('"').replace("\\\\", "\\") for part in re.split(r"\s*\+\s*(?=[\"_])", expr))
    assert re.fullmatch(pattern, str(e.value)), (pattern, str(e.value))


def test_an_export_that_made_no_dated_folder_looks_at_no_neighbour(tmp_path, tagged):
    left = _dead(tmp_path / "202601010101_OpenOmniscience_Backup" / ".bak-build-1")
    assert sb.sweep_neighbour_exports(tmp_path / "my-backup") == [] and left.exists()


def test_the_room_is_checked_in_the_data_folder_before_anything_is_copied(home, tmp_path, monkeypatch):
    from src.backup.artifact import BackupSpaceError

    monkeypatch.setattr("src.backup.folder_backup.free_bytes", lambda p: 0 if home in p.parents else 10**12)
    with pytest.raises(BackupSpaceError, match="the app's data folder"):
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
