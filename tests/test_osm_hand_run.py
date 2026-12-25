"""Row 1382: the map scripts run by hand use the folder the app uses and refuse a passphrase that does not open the library.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from src.osm import hand_run as H
from tests._osm_lane_helpers import FIXTURE

ROOT = Path(__file__).resolve().parent.parent
RIGHT, WRONG = "correct horse battery 41", "correct horse battery 14"


@pytest.fixture
def install(tmp_path, monkeypatch):
    """An install folder whose ``oo.env`` holds the text given; answers the default data folder a start without it would use."""
    from src import launch_env, paths

    root, usual = tmp_path / "install", tmp_path / "usual"
    root.mkdir()
    usual.mkdir()
    for name in (*launch_env.NAMES, launch_env.READ_MARK):
        monkeypatch.setenv(name, "x")  # so that whatever the code sets is undone after the test
        monkeypatch.delenv(name)

    def start(text: str, **env: str) -> Path:
        (root / "oo.env").write_text(text, encoding="utf-8")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(paths, "LAUNCH", launch_env.settle(root / "oo.env", lambda _xdg: usual))
        monkeypatch.setattr(paths, "repo_root", lambda: root)
        monkeypatch.setattr(paths, "_default_dir", lambda _xdg: usual)
        return usual

    return start


def test_the_folder_recorded_at_setup_is_used(install, tmp_path):
    chosen = tmp_path / "my $data é"
    chosen.mkdir()
    install(f"export OO_PORT=1\nexport OO_DATA_DIR=/old\nexport OO_DATA_DIR={shlex.quote(str(chosen))}\nexport DATABASE_URL=sqlite:///data/lib.db\n")
    assert H.use_the_apps_folder() == str(chosen)
    assert os.environ["DATABASE_URL"] == f"sqlite:///{tmp_path / 'install' / 'data' / 'lib.db'}"


def test_a_folder_given_for_the_run_wins_and_a_relative_library_leads_from_the_install_folder(install, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    install("export OO_DATA_DIR=/elsewhere\n", OO_DATA_DIR=str(tmp_path / "given"), DATABASE_URL="sqlite:///data/lib.db")
    assert H.use_the_apps_folder() == str(tmp_path / "given")
    assert os.environ["DATABASE_URL"] == f"sqlite:///{tmp_path / 'install' / 'data' / 'lib.db'}"


def test_two_libraries_end_the_run(install, tmp_path):
    """The app opens the default one there, so map data written in the recorded folder would never be seen, under whatever passphrase."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (tmp_path / "usual").joinpath("open_omniscience.db").write_bytes(b"x")
    (chosen / "open_omniscience.db").write_bytes(b"x")
    install(f"export OO_DATA_DIR={shlex.quote(str(chosen))}\n")
    with pytest.raises(H.HandRunRefused, match="there is also a library in"):
        H.use_the_apps_folder()
    (chosen / "open_omniscience.db").unlink()
    assert H.use_the_apps_folder() == str(tmp_path / "usual"), "only one library: the folder the app opens"


def test_a_record_only_a_shell_could_judge_ends_the_run(install, tmp_path):
    chosen, made = tmp_path / "chosen", tmp_path / "made"
    chosen.mkdir()
    for text in (f"if false; then\nexport OO_DATA_DIR={chosen}\nfi\n", f"export OO_DATA_DIR=$(touch {made})\n", "export OO_DATA_DIR=${HOME}/x\n",
                 "export OO_DATA_DIR='unclosed\n", "export OO_PORT=1 OO_DATA_DIR=/x\n"):
        install(text)
        with pytest.raises(H.HandRunRefused, match="could not be read exactly"):
            H.use_the_apps_folder()
    assert not made.exists() and not list(chosen.iterdir())


def test_a_recorded_folder_that_is_not_there_is_refused_and_not_made(install, tmp_path):
    gone = tmp_path / "unplugged"
    install(f"export OO_DATA_DIR={shlex.quote(str(gone))}\n")
    with pytest.raises(H.HandRunRefused, match="not there now"):
        H.use_the_apps_folder()
    assert not gone.exists()


def _run(script: str, folder: Path, passphrase: str | None, *more: str, **extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("OO_DB_PLAINTEXT", "OO_DB_PASSPHRASE", "DATABASE_URL")}
    env["OO_DATA_DIR"] = str(folder)
    if passphrase:
        env["OO_DB_PASSPHRASE"] = passphrase
    env.update(extra)
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), "--extract", str(FIXTURE), "--country", "ZZ", "--reader", "python", *more],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120, check=False,
    )


@pytest.fixture
def library(tmp_path):
    """A folder with an encrypted library made with RIGHT, and no map data yet."""
    pytest.importorskip("sqlcipher3")
    from src.database.connect import connect

    folder = tmp_path / "data"
    folder.mkdir()
    conn = connect(folder / "open_omniscience.db", key=RIGHT, create_encrypted=True)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    return folder


@pytest.mark.parametrize("script,more", [("osm_ingest.py", ()), ("osm_history_ingest.py", ("--history", str(FIXTURE)))])
def test_a_mistyped_passphrase_writes_nothing(library, script, more):
    before = sorted(p.name for p in library.iterdir())
    got = _run(script, library, WRONG, *more)
    assert got.returncode == 2 and "does not open the library" in got.stdout, got.stdout + got.stderr
    assert str(library) in got.stderr
    assert WRONG not in got.stdout + got.stderr
    assert not (library / "osm.db").exists(), "the first read would have made a file the app cannot open"
    assert [n for n in before if n.endswith(".db")] == [p.name for p in library.iterdir() if p.name.endswith(".db")]


def test_the_right_passphrase_reads_the_country_and_the_library_key_opens_it(library):
    from src.database.connect import connect

    got = _run("osm_ingest.py", library, RIGHT)
    assert got.returncode == 0, got.stdout + got.stderr
    assert json.loads(got.stdout)["alpha3"] == "ZZZ", "stdout is the recorded row alone"
    conn = connect(library / "osm.db", key=RIGHT, read_only=True)
    assert conn.execute("SELECT count(*) FROM osm_objects").fetchone()[0] > 0
    conn.close()


def test_no_passphrase_is_refused_as_before(library):
    got = _run("osm_ingest.py", library, None)
    assert got.returncode == 2 and "set OO_DB_PASSPHRASE" in got.stdout, got.stdout


def test_a_passphrase_for_an_unencrypted_library_is_refused(tmp_path):
    """It used to write map data under a passphrase the app never asks for, which the app then could not open."""
    import sqlite3

    with sqlite3.connect(tmp_path / "open_omniscience.db") as conn:
        conn.execute("CREATE TABLE t (x)")
    conn.close()
    got = _run("osm_ingest.py", tmp_path, WRONG)
    assert got.returncode == 2 and "is not encrypted" in got.stdout, got.stdout + got.stderr
    assert not (tmp_path / "osm.db").exists()
    assert _run("osm_ingest.py", tmp_path, None, OO_DB_PLAINTEXT="1").returncode == 0, "what the refusal says to do"


def test_a_library_placed_elsewhere_is_the_one_the_passphrase_is_checked_against(library, tmp_path):
    folder = tmp_path / "other"
    folder.mkdir()
    url = f"sqlite:///{library / 'open_omniscience.db'}"
    got = _run("osm_ingest.py", folder, WRONG, DATABASE_URL=url)
    assert got.returncode == 2 and "does not open the library" in got.stdout, got.stdout + got.stderr
    assert not (folder / "osm.db").exists()


@pytest.mark.parametrize("passphrase", [None, WRONG])
def test_no_unencrypted_map_data_is_written_beside_an_encrypted_library(library, tmp_path, passphrase):
    folder = tmp_path / "other"
    folder.mkdir()
    url = f"sqlite:///{library / 'open_omniscience.db'}"
    got = _run("osm_ingest.py", folder, passphrase, DATABASE_URL=url, OO_DB_PLAINTEXT="1")
    assert got.returncode == 2 and "is encrypted and OO_DB_PLAINTEXT is set" in got.stdout, got.stdout + got.stderr
    assert not (folder / "osm.db").exists()


def test_the_store_itself_refuses_it_too(library, tmp_path, monkeypatch):
    from src.versioned import store

    folder = tmp_path / "other"
    folder.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{library / 'open_omniscience.db'}")
    with pytest.raises(store.PlaintextLaneRefused):
        store.create_lane("osm")


def test_a_library_that_is_not_where_the_run_says_is_refused(tmp_path):
    got = _run("osm_ingest.py", tmp_path, RIGHT, DATABASE_URL=f"sqlite:///{tmp_path / 'gone.db'}")
    assert got.returncode == 2 and "is not there" in got.stdout, got.stdout + got.stderr
    assert not (tmp_path / "osm.db").exists()


def test_a_library_that_cannot_be_read_is_refused(library, monkeypatch):
    from src.api import unlock
    from src.database import connect

    monkeypatch.setattr(unlock, "main_db_path", lambda: library / "open_omniscience.db")
    monkeypatch.setattr(connect, "is_encrypted_file", lambda p: None)
    monkeypatch.setenv("OO_DB_PASSPHRASE", RIGHT)
    monkeypatch.delenv("OO_DB_PLAINTEXT", raising=False)
    with pytest.raises(H.HandRunRefused, match="could not be read"):
        H.refuse_a_wrong_passphrase()
