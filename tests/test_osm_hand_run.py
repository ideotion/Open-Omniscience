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
def env_file(tmp_path, monkeypatch):
    from src.safety import data_location

    path = tmp_path / "install" / "oo.env"
    path.parent.mkdir()
    monkeypatch.setattr(data_location, "env_file_path", lambda: path)
    monkeypatch.setenv("OO_DATA_DIR", "x")  # so that whatever the code sets is undone after the test
    monkeypatch.setenv("OO_DATA_VOLUME_ID", "x")
    monkeypatch.delenv("OO_DATA_DIR")
    monkeypatch.delenv("OO_DATA_VOLUME_ID")
    monkeypatch.setenv("DATABASE_URL", "x")
    monkeypatch.delenv("DATABASE_URL")
    return path


def test_a_library_placed_by_oo_env_is_found_from_the_install_folder(env_file, tmp_path, monkeypatch):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    monkeypatch.chdir(tmp_path)
    env_file.write_text(f"# DATABASE_URL and OO_DATA_DIR, once chosen\nexport OO_LOGS=$OO_DATA_DIR/x\nexport OO_DATA_DIR={chosen}\nexport DATABASE_URL=sqlite:///data/lib.db\n", encoding="utf-8")
    H.use_the_apps_folder()
    assert os.environ["DATABASE_URL"] == f"sqlite:///{env_file.parent / 'data' / 'lib.db'}"


@pytest.mark.parametrize("line", ["export OO_PORT=1 OO_DATA_DIR=/x", "[ -n x ] && export OO_DATA_DIR=/x", "export OO_PORT=1 DATABASE_URL=sqlite:////x.db"])
def test_a_line_that_sets_them_another_way_is_refused_not_passed_over(env_file, line):
    env_file.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(H.HandRunRefused, match="does not read"):
        H.use_the_apps_folder()


def test_the_folder_recorded_at_setup_is_used(env_file, tmp_path):
    chosen = tmp_path / "my $data é"
    chosen.mkdir()
    env_file.write_text(f"export OO_PORT=1\nexport OO_DATA_DIR=/old\nexport OO_DATA_DIR={shlex.quote(str(chosen))}\n", encoding="utf-8")
    assert H.use_the_apps_folder() == str(chosen)


def test_a_folder_given_for_the_run_wins(env_file, tmp_path, monkeypatch):
    env_file.write_text("export OO_DATA_DIR=/elsewhere\n", encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "given"))
    assert H.use_the_apps_folder() == str(tmp_path / "given")


def test_the_file_is_read_and_never_run(env_file, tmp_path):
    made = tmp_path / "made"
    for value in (f"$(touch {made})", f"`touch {made}`", "$'/caf\\303\\251'", "${HOME}/x", "/x/$USER", '"/x/$USER"', "a b", "'unclosed"):
        env_file.write_text(f"export OO_DATA_DIR={value}\n", encoding="utf-8")
        with pytest.raises(H.HandRunRefused):
            H.use_the_apps_folder()
        assert "OO_DATA_DIR" not in os.environ
    assert not made.exists()


def test_a_recorded_folder_that_is_not_there_is_refused_and_not_made(env_file, tmp_path):
    gone = tmp_path / "unplugged"
    env_file.write_text(f"export OO_DATA_DIR={gone}\n", encoding="utf-8")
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
