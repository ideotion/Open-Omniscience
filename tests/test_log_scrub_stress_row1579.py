"""Rows 1579 and 1627: the log is overwritten while other connections, another program and an import save to the same library.

An earlier version of the overwrite could destroy the library when another connection's save landed at one exact moment. The tests in
``test_log_scrub_row1579.py`` put a save at that moment; these let the saves fall where they fall, for as long as ``OO_LOG_STRESS_S`` says
(seconds per test), and then ask SQLite to check the whole library and count that every save answered as done is in it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("sqlcipher3")

_REPO = Path(__file__).resolve().parents[1]
_KEY = "a made-up passphrase"
_SECONDS = float(os.environ.get("OO_LOG_STRESS_S") or 6)

#: The other program: it saves with hardly a pause until told to stop (rarely once the file ``calm`` is there), and prints how many saves were
#: answered as done.
_WRITER = """
    import sys, time
    from pathlib import Path
    import sqlcipher3.dbapi2 as sqlcipher

    path, who, stop, pause = sys.argv[1], sys.argv[2], Path(sys.argv[3]), float(sys.argv[4])
    calm = stop.with_name("calm")
    conn = sqlcipher.connect(path, isolation_level=None, timeout=60)
    conn.execute("PRAGMA key = 'a made-up passphrase'")
    conn.execute("PRAGMA cipher_page_size = 16384")  # the app's own
    conn.execute("PRAGMA busy_timeout = 60000")
    done, until = 0, time.monotonic() + 600
    while not stop.exists() and time.monotonic() < until:
        conn.execute("INSERT INTO oo_stress (who, x) VALUES (?, randomblob(20000))", (who,))
        done += 1
        time.sleep(0.5 if calm.exists() else pause)
    conn.close()
    print(done)
"""

#: The app's side of the import test: the real restore, three times over, while threads of this program save and empty the log.
_IMPORTS = """
    import contextlib, io, json, sys, threading, time
    from pathlib import Path

    from src.ingest import activate_kill_switch

    activate_kill_switch()
    from sqlalchemy import text

    from src.database.library_generation import StaleLibraryError
    from src.database.log_scrub import STORE_FILE, scrub_before_emptying
    from src.database.session import engine, init_db
    from src.database.writer import write_lock
    from tests import torture_helper

    from src.backup import merge

    # The import puts its library in place in one moment, in which this program's guard keeps its own threads out and nothing keeps another program
    # out (row 1678). So the second program is asked to close the library for that moment, and it is opened once before the others go on.
    replace, ask, away, moment = merge.swap_in_corpus, Path(sys.argv[1]), Path(sys.argv[2]), threading.Event()

    def replace_alone(*args, **kwargs):
        ask.touch()
        until = time.monotonic() + 120
        while not away.exists():
            if time.monotonic() > until:
                raise RuntimeError("the second program did not close the library")
            time.sleep(0.02)
        moment.set()
        try:
            return replace(*args, **kwargs)
        finally:
            for _ in range(50):
                with contextlib.suppress(Exception), engine.connect():
                    break
                time.sleep(0.1)
            moment.clear()
            ask.unlink()
            while away.exists() and time.monotonic() < until:
                time.sleep(0.02)

    merge.swap_in_corpus = replace_alone
    init_db()
    stop, counts, faults = threading.Event(), {"emptied": 0, "overwrote": 0, "saves": 0, "refused": 0}, []

    def save():
        while not stop.is_set():
            if moment.is_set():
                time.sleep(0.01)
                continue
            try:
                with write_lock(), engine.begin() as c:
                    c.execute(text("INSERT INTO oo_stress (who, x) VALUES ('app', randomblob(20000))"))
                counts["saves"] += 1
            except StaleLibraryError:
                counts["refused"] += 1  # said, and nothing saved: the import was putting its library in place
            except Exception as exc:
                faults.append(f"save: {type(exc).__name__}: {exc}"[:300])
            time.sleep(0.01)

    def empty():
        while not stop.is_set():
            if moment.is_set():
                time.sleep(0.01)
                continue
            try:
                with engine.connect() as c:
                    raw = c.connection.driver_connection
                    counts["overwrote"] += scrub_before_emptying(raw, c.connection.info.get(STORE_FILE)) is not None
                    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                counts["emptied"] += 1
            except StaleLibraryError:
                counts["refused"] += 1
            except Exception as exc:
                faults.append(f"empty: {type(exc).__name__}: {exc}"[:300])
            time.sleep(0.05)

    threads = [threading.Thread(target=f, daemon=True) for f in (save, save, empty)]
    for t in threads:
        t.start()
    answers, artifacts = [], sys.argv[3:]
    for artifact in artifacts:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sys.argv = ["torture_helper", "merge", artifact, "--passphrase", "pw-k", "--commit"]
            torture_helper.main()
        answer = json.loads(out.getvalue().strip().splitlines()[-1])
        report = answer.get("report") or {}
        answers.append({"committed": report.get("committed"), "refused": report.get("refused"), "error": answer.get("message")})
        time.sleep(0.5)
    before = counts["saves"]
    time.sleep(2)
    stop.set()
    for t in threads:
        t.join(120)
    counts["saves after the last import"] = counts["saves"] - before
    print(json.dumps({"answers": answers, "counts": counts, "faults": sorted(faults, key=lambda f: "locked" in f)[:5], "stuck": sum(t.is_alive() for t in threads)}))
"""

#: A second program of the app's own on the same library. It closes its connection after every few saves and opens the library again, as a program
#: that comes and goes does: so it follows the library an import puts in place. While the library is replaced it stays away, when asked.
_SECOND = """
    import json, sys, time
    from pathlib import Path

    from src.ingest import activate_kill_switch

    activate_kill_switch()
    from sqlalchemy import text

    from src.database.library_generation import StaleLibraryError
    from src.database.session import engine

    stop, ask, away = (Path(a) for a in sys.argv[1:4])
    saves, refused, faults = 0, 0, []
    until = time.monotonic() + 600
    while not stop.exists() and time.monotonic() < until:
        for _ in range(10):
            try:
                with engine.begin() as c:
                    c.execute(text("INSERT INTO oo_stress (who, x) VALUES ('second', randomblob(20000))"))
                saves += 1
            except StaleLibraryError:
                refused += 1
            except Exception as exc:
                faults.append(f"{type(exc).__name__}: {exc}"[:300])
            time.sleep(0.01)
            if ask.exists():
                break
        engine.dispose()
        if ask.exists():
            away.touch()
            while ask.exists() and not stop.exists():
                time.sleep(0.02)
            away.unlink()
        time.sleep(0.3)
    print(json.dumps({"saves": saves, "refused": refused, "faults": sorted(faults, key=lambda f: "locked" in f)[:5], "failed": len(faults)}))
"""


def _env(data: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("OO_DB_PLAINTEXT", "DATABASE_URL")}
    env.update(OO_DATA_DIR=str(data), OO_DB_PASSPHRASE=_KEY, PYTHONPATH=str(_REPO), PYTHONIOENCODING="utf-8")
    return env


def _start(code: str, *args: object, env: dict[str, str] | None = None) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), *map(str, args)], cwd=str(_REPO), env=env, text=True,
                            encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _answer(proc: subprocess.Popen, limit: float = 500) -> str:
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        proc.kill()  # never left running behind a failed test
        raise AssertionError(f"no answer after {limit:.0f} s:\n{proc.communicate()[1][-3000:]}") from None
    assert proc.returncode == 0, err[-3000:]
    return out.strip().splitlines()[-1]


def _open(path: Path):
    import sqlcipher3.dbapi2 as sqlcipher

    conn = sqlcipher.connect(str(path), isolation_level=None, timeout=60, check_same_thread=False)
    conn.execute(f"PRAGMA key = '{_KEY}'")
    conn.execute("PRAGMA cipher_page_size = 16384")  # the app's own
    conn.execute("PRAGMA journal_mode = WAL").fetchall()
    return conn


def _checked(path: Path) -> dict[str, int]:
    """SQLite's own check of the whole library, then the saves in it by who made them."""
    conn = _open(path)
    try:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA cipher_integrity_check").fetchall() == []
        return dict(conn.execute("SELECT who, count(*) FROM oo_stress GROUP BY who").fetchall())
    finally:
        conn.close()


#: Between two saves, between two emptyings. An emptying needs something in the log to overwrite: without a rest between two of them the plain
#: emptying nearly always comes first, and nothing is tried.
@pytest.mark.parametrize("pause,rest", [(0.0005, 0.1), (0.005, 0.1), (0.02, 0.2)])
def test_saves_from_other_connections_and_another_program_while_the_log_is_emptied(tmp_path, monkeypatch, pause, rest):
    from src.database import connect as connect_mod
    from src.database.file_identity import identity
    from src.database.log_scrub import scrub_before_emptying

    monkeypatch.setattr(connect_mod, "_passphrase", _KEY, raising=False)
    path, stop, calm = tmp_path / "open_omniscience.db", tmp_path / "stop", tmp_path / "calm"
    conn = _open(path)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version VALUES ('0123abc')")
    conn.execute("CREATE TABLE oo_stress (id INTEGER PRIMARY KEY, who TEXT, x BLOB)")
    opened = identity(path)  # nobody replaces it in this test
    done: dict[str, int] = {"here 0": 0, "here 1": 0}
    faults: list[str] = []

    def save(who: str) -> None:
        mine = _open(path)
        try:
            while not stop.exists():
                mine.execute("INSERT INTO oo_stress (who, x) VALUES (?, randomblob(20000))", (who,))
                done[who] += 1
                time.sleep(0.5 if calm.exists() else pause)
        except Exception as exc:  # noqa: BLE001 - named in the test's own answer below
            faults.append(f"{type(exc).__name__}: {exc}")
        finally:
            mine.close()

    others = [_start(_WRITER, path, f"other {n}", stop, pause) for n in range(2)]
    here = [threading.Thread(target=save, args=(who,)) for who in done]
    for t in here:
        t.start()
    emptied = overwrote = 0
    until = time.monotonic() + _SECONDS
    try:
        while time.monotonic() < until or (overwrote < 3 and time.monotonic() < until + 60):
            overwrote += scrub_before_emptying(conn, opened) is not None
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            emptied += 1
            if time.monotonic() >= until:  # a slow disk: some writer always holds the log, and the overwrite never waits for one
                calm.touch()
            time.sleep(rest)
    finally:
        stop.touch()
        for t in here:
            t.join(120)
    for n, proc in enumerate(others):
        done[f"other {n}"] = int(_answer(proc))
    conn.close()
    print({"pause": pause, "rest": rest, "emptied": emptied, "overwrote": overwrote, "saves": done})
    assert not faults
    assert overwrote >= 3  # otherwise next to nothing was tried
    assert _checked(path) == {who: n for who, n in done.items() if n}


def test_imports_while_the_app_and_another_program_save_and_the_log_is_emptied(tmp_path):
    """The saves here go on right through an import, which the app's own jobs do not do: they wait, because the import puts a copy made at
    its start in the library's place. So only the saves after the last import are counted; what is asked of the rest is a whole library."""
    data = tmp_path / "live"
    artifacts = []
    data.mkdir()
    helper = str(Path(__file__).with_name("torture_helper.py"))

    def build(env: dict[str, str], *args: str) -> None:
        done = subprocess.run([sys.executable, helper, "build", *args], cwd=str(_REPO), env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=300)
        assert done.returncode == 0, done.stderr[-3000:]

    build(_env(data), "A")
    for n in range(3):
        other, artifact = tmp_path / f"backup{n}", tmp_path / f"b{n}.ooenc"
        other.mkdir()
        build(_env(other), "B", "--tag", f"t{n}", "--artifact", str(artifact), "--passphrase", "pw-k")
        artifacts.append(artifact)
    path, stop = data / "open_omniscience.db", tmp_path / "stop"
    conn = _open(path)
    articles = conn.execute("SELECT count(*) FROM articles").fetchone()[0]
    conn.execute("CREATE TABLE oo_stress (id INTEGER PRIMARY KEY, who TEXT, x BLOB)")
    conn.execute("INSERT INTO oo_stress (who, x) VALUES ('before', randomblob(20000))")
    conn.close()

    moment = tmp_path / "ask", tmp_path / "away"
    app = _start(_IMPORTS, *moment, *artifacts, env=_env(data))
    second = _start(_SECOND, stop, *moment, env=_env(data))
    try:
        said = json.loads(_answer(app))
    finally:
        stop.touch()
        also = json.loads(_answer(second))
    print(said, also)
    # A refusal because the file is in use is not a fault: several connections may put a library just imported into its log mode at once.
    assert also["saves"] and all("locked" in f for f in also["faults"]), also
    assert not said["stuck"] and all("locked" in f for f in said["faults"]), said
    assert said["counts"]["overwrote"] and said["counts"]["saves"]
    kept = _checked(path)
    print("in the library:", kept)
    assert kept["before"] == 1 and kept["second"]
    assert kept["app"] >= said["counts"]["saves after the last import"] > 0
    committed = sum(bool(a["committed"]) for a in said["answers"])
    assert committed, said["answers"]
    conn = _open(path)
    try:
        assert conn.execute("SELECT count(*) FROM articles").fetchone()[0] > articles
    finally:
        conn.close()
