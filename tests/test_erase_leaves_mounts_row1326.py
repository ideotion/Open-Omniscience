"""Row 1326: the panic wipe leaves alone what is mounted inside the data folder from another place, and names it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A folder of the same disk mounted inside the data folder (a bind mount) shows no other device number, so the walks entered it,
overwrote the operator's files at their real place and removed them. Now a folder is entered only when it was reached through
the same mount as the data folder (Linux names the mount of an open folder), and every entry the system's mount table lists is
left alone, a mounted file included. Each one is named in the report, which is then never a clean one.

An unprivileged test cannot mount anything, so the mount table is given to the code, and in one test the mount an open folder
was reached through.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.safety import crypto_erase, uninstall
from tests.js_source_helper import function_source, python_function_source

REPO = Path(__file__).resolve().parents[1]
SAID = "mounted inside the data folder from another place"


@pytest.fixture
def base(tmp_path: Path) -> Path:
    b = tmp_path / "OOS data"
    (b / "attached" / "sub").mkdir(parents=True)
    (b / "attached" / "thesis.txt").write_bytes(b"mine")
    (b / "attached" / "sub" / "photo.bin").write_bytes(b"mine too")
    (b / "annotations").mkdir()
    (b / "annotations" / "a.jsonl").write_bytes(b"the app's")
    (b / "open_omniscience.db").write_bytes(b"\x07" * 9000)
    return b


def _mounted(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    """The mount table lists ``paths``, and an open folder among them says it was reached through another mount, as the kernel does."""
    inodes = {os.stat(p).st_ino for p in paths}
    monkeypatch.setattr(uninstall, "_mount_points", lambda: {os.path.realpath(p) for p in paths})
    monkeypatch.setattr(crypto_erase, "_mount_id", lambda fd: "77" if os.fstat(fd).st_ino in inodes else "1")


def _kept(base: Path) -> bool:
    a = base / "attached"
    return (a / "thesis.txt").read_bytes() == b"mine" and (a / "sub" / "photo.bin").read_bytes() == b"mine too"


@pytest.mark.parametrize("names_stay", [True, False], ids=["retried as on Windows", "no retry"])
@pytest.mark.parametrize("by_handle", [True, False])
def test_a_folder_mounted_in_the_data_folder_is_left_whole_and_named(base, monkeypatch, by_handle, names_stay):
    _mounted(monkeypatch, base / "attached")
    monkeypatch.setattr(crypto_erase, "_open_names_stay", lambda: names_stay)
    if not by_handle:
        monkeypatch.setattr(crypto_erase, "_walk_fd", lambda hold: None)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert _kept(base)
    assert not (base / "open_omniscience.db").exists() and not (base / "annotations" / "a.jsonl").exists()
    assert report["mounts_left"] == [str(base / "attached")]
    assert report["removed"] is False and report["unlisted_folders"] == 0
    assert SAID in report["limit"] and "nothing in the erased library can be read" not in report["limit"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux names the mount an open folder was reached through")
def test_the_mount_of_the_open_folder_is_enough_without_the_table(base, monkeypatch):
    """A mount made after the table was read, or a table that cannot be read."""
    _mounted(monkeypatch, base / "attached")
    monkeypatch.setattr(uninstall, "_mount_points", set)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert _kept(base) and report["mounts_left"] == [str(base / "attached")]


@pytest.mark.skipif(sys.platform != "linux", reason="/proc is Linux's")
def test_the_mount_id_is_read_from_the_system(tmp_path):
    a, b, c = (os.open(p, os.O_RDONLY) for p in (tmp_path, tmp_path.parent, "/proc"))
    try:
        assert crypto_erase._mount_id(a) and crypto_erase._mount_id(a) == crypto_erase._mount_id(b) != crypto_erase._mount_id(c)
    finally:
        for fd in (a, b, c):
            os.close(fd)


@pytest.mark.parametrize("by_handle", [True, False])
def test_a_file_mounted_in_the_data_folder_is_never_written(base, monkeypatch, by_handle):
    f = base / "annotations" / "mine.txt"
    f.write_bytes(b"mounted over")
    _mounted(monkeypatch, f)
    if not by_handle:
        monkeypatch.setattr(crypto_erase, "_walk_fd", lambda hold: None)
    seen: list[bytes] = []
    real = crypto_erase._remove_base
    # a real mounted file cannot be unlinked (EBUSY); this one can, so it is read before the folder's removal
    monkeypatch.setattr(crypto_erase, "_remove_base", lambda *a: seen.append(f.read_bytes()) or real(*a))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert seen == [b"mounted over"] and report["mounts_left"][0] == str(f)


def test_a_mounted_model_store_is_left_and_named(base, monkeypatch):
    store = base / "models" / "ollama"
    (store / "blobs").mkdir(parents=True)
    (store / "blobs" / "sha256-1").write_bytes(b"shared")
    _mounted(monkeypatch, store)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert (store / "blobs" / "sha256-1").read_bytes() == b"shared"
    assert str(store) in report["mounts_left"] and report["removed"] is False


def test_a_data_folder_that_is_itself_a_mount_is_still_erased(base, monkeypatch):
    monkeypatch.setattr(uninstall, "_mount_points", lambda: {os.path.realpath(base), os.path.realpath(base.parent)})
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert report["mounts_left"] == [] and not (base / "open_omniscience.db").exists()


def test_a_mounted_keys_folder_is_named_and_a_strange_name_can_be_answered(base, monkeypatch):
    import json

    (base / "keys").mkdir()
    (base / "keys" / "custody_ed25519.pem").write_bytes(b"k")
    monkeypatch.setattr(crypto_erase, "_mounts_below", lambda b: frozenset({base / "keys"} if b == base else ()))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert report["mounts_left"] == [str(base / "keys")] and SAID in report["limit"]
    said = crypto_erase.answerable({"mounts_left": ["a\udcff"], "audit_logs": {"left": ["b\udcff"]}, "n": 1, "none": None})
    assert json.loads(json.dumps(said, ensure_ascii=False).encode("utf-8")) == {
        "mounts_left": ["a\\udcff"], "audit_logs": {"left": ["b\\udcff"]}, "n": 1, "none": None}
    route = (REPO / "src" / "api" / "safety.py").read_text(encoding="utf-8")
    assert "return answerable(report)" in python_function_source(route, "panic")


@pytest.mark.skipif(sys.platform == "win32", reason="the removal goes by path there")
@pytest.mark.parametrize("known", [True, False])
def test_a_folder_judged_by_what_it_holds_is_left_whole_when_it_is_the_mount(base, monkeypatch, known):
    """``models/ollama`` is the app's by its shape, but nothing in a mounted ``models`` is taken, the mount's id known or not."""
    blob = base / "models" / "ollama" / "blobs" / "sha256-1"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"mine")
    _mounted(monkeypatch, base / "models")
    if not known:
        monkeypatch.setattr(crypto_erase, "_mount_id", lambda fd: None)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert blob.read_bytes() == b"mine" and report["mounts_left"] == [str(base / "models")]
    assert report["removed"] is False


def test_the_mount_filter_names_the_mount_an_entry_is_in(base, monkeypatch):
    _mounted(monkeypatch, base / "attached")
    named = []
    mounted = crypto_erase._mount_filter(base, lambda e: named.append(e.filename))
    assert mounted(base / "attached" / "sub" / "photo.bin") and not mounted(base / "annotations")
    assert named == [str(base / "attached")]


@pytest.mark.skipif(sys.platform == "win32", reason="the removal goes by path there")
def test_without_a_mount_id_the_table_still_keeps_the_mount(base, monkeypatch):
    _mounted(monkeypatch, base / "annotations")
    monkeypatch.setattr(crypto_erase, "_mount_id", lambda fd: None)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert (base / "annotations" / "a.jsonl").read_bytes() == b"the app's"
    assert report["mounts_left"] == [str(base / "annotations")]


@pytest.mark.skipif(sys.platform == "win32", reason="the removal goes by path there")
def test_a_folder_whose_mount_cannot_be_read_is_not_called_a_mount(base, monkeypatch):
    _mounted(monkeypatch)
    ident = os.stat(base / "annotations").st_ino
    monkeypatch.setattr(crypto_erase, "_mount_id", lambda fd: None if os.fstat(fd).st_ino == ident else "1")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    assert report["mounts_left"] == [] and report["unlisted_folders"] == 1


@pytest.mark.parametrize("left", [True, False])
def test_the_terminal_erase_ends_with_3_when_it_left_a_mount(tmp_path, monkeypatch, capsys, left):
    """Row 1403's status: 0 is only for an erase with nothing left to doubt. The wipe itself is stood in for: nothing is erased here."""
    from src.api import _panic_precheck, main

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(_panic_precheck, "target_was_there", True)
    monkeypatch.setattr(main, "_library_elsewhere", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(main, "_main_db_file", lambda: None)
    monkeypatch.setattr("src.safety.panic_wipe", lambda **_k: {
        "files_wiped": 3, "files_seen": 3, "data_dir": str(tmp_path / "data"), "scope": "data-folder", "removed": not left, "limit": "",
        "other_holder": "none", "mounts_left": [str(tmp_path / "data" / "attached")] if left else []})
    if left:
        with pytest.raises(SystemExit) as ended:
            main._panic_cli(force=True, one_of_both=True)
        assert ended.value.code == 3 and "mounted inside the data folder" in capsys.readouterr().out
    else:
        main._panic_cli(force=True, one_of_both=True)


def test_the_pages_say_it_and_never_call_it_clean():
    unlock = (REPO / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    page = (REPO / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert "mounts_left" in function_source(unlock, "_eraseClean") and SAID in function_source(unlock, "_lockPanicLines")
    assert SAID in page
    clean = next(ln for ln in page.splitlines() if "const clean = holder ===" in ln)
    assert "!mountsLeft.length" in clean


@pytest.mark.skipif(sys.platform != "win32", reason="a junction is Windows's")
@pytest.mark.parametrize("held", [False, True], ids=["free", "a name held open"])
def test_what_a_real_junction_leads_to_is_kept_on_windows(base, tmp_path, held):
    """``mklink /J``: the junction goes as a link does, and what it leads to is never touched."""
    away = tmp_path / "away"
    (away / "sub").mkdir(parents=True)
    (away / "thesis.txt").write_bytes(b"mine")
    (away / "sub" / "photo.bin").write_bytes(b"mine too")
    links = (base / "elsewhere", base / "annotations" / "elsewhere")
    for at in links:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(away)], check=True, capture_output=True)
    hold = open(base / "attached" / "thesis.txt", "rb") if held else None  # noqa: SIM115 - closed below
    try:
        crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
    finally:
        if hold is not None:
            hold.close()
    assert (away / "thesis.txt").read_bytes() == b"mine" and (away / "sub" / "photo.bin").read_bytes() == b"mine too"
    assert not (base / "open_omniscience.db").exists() and not any(map(os.path.lexists, links))


@pytest.mark.skipif(sys.platform != "win32", reason="a junction is Windows's")
def test_the_second_try_takes_a_real_junction_as_a_link_on_windows(base, tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    (away / "thesis.txt").write_bytes(b"mine")
    link = base / "annotations" / "elsewhere"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(away)], check=True, capture_output=True)
    entry = crypto_erase._retry_entry(base, whole=False, names=["annotations"])
    assert entry is not None and [parts for parts, _d, _i in entry["tree"]] == [("annotations",), ("annotations", "a.jsonl"), ("annotations", "elsewhere")]
    crypto_erase._RETRY_NAMES[-1326] = entry
    crypto_erase.retry_names_left(-1326)
    assert not os.path.lexists(base / "annotations") and (away / "thesis.txt").read_bytes() == b"mine"


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("GITHUB_ACTIONS"),
                    reason="makes and mounts a small disk image, which needs an administrator: on the throwaway CI machine only")
def test_a_real_volume_mounted_in_the_data_folder_keeps_its_files_on_windows(base, tmp_path):
    """A disk of its own, mounted on a folder of the data folder and on a second one, through which it is read after the wipe."""
    image, second = tmp_path / "disk.vhd", tmp_path / "second"
    inside = base / "drive"
    inside.mkdir()
    second.mkdir()

    def diskpart(*lines: str) -> subprocess.CompletedProcess[bytes]:
        script = tmp_path / "diskpart.txt"
        script.write_text("\n".join(lines) + "\n", encoding="ascii")
        return subprocess.run(["diskpart", "/s", str(script)], capture_output=True, timeout=300)

    made = diskpart(f'create vdisk file="{image}" maximum=64 type=expandable', f'select vdisk file="{image}"', "attach vdisk",
                    "create partition primary", "format fs=ntfs quick", f'assign mount="{inside}"', f'assign mount="{second}"')
    try:
        assert made.returncode == 0 and os.path.ismount(inside) and os.path.ismount(second), made.stdout.decode(errors="replace")
        (inside / "sub").mkdir()
        (inside / "thesis.txt").write_bytes(b"mine")
        (inside / "sub" / "photo.bin").write_bytes(b"mine too")
        crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
        assert (second / "thesis.txt").read_bytes() == b"mine" and (second / "sub" / "photo.bin").read_bytes() == b"mine too"
        assert not (base / "open_omniscience.db").exists() and not os.path.lexists(inside)
    finally:
        diskpart(f'select vdisk file="{image}"', "detach vdisk")
