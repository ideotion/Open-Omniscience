"""Row 1652: what a link in the data folder leads to, inside the app folder, is never deleted with that folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every uninstall here is a real one in a throwaway folder of the test's own: the child of row 1499's test checks each path it would touch
before it asks, and refuses one outside that folder.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.safety import uninstall as U
from src.safety import uninstall_links as K
from tests._app_install import with_app_ident
from tests._watcher_script import watcher_file
from tests.js_source_helper import function_source, read_static
from tests.test_uninstall_library_elsewhere_row1499 import _uninstall, place, posix_only  # noqa: F401 - ``place`` is a fixture

WORDS = b"SQLite format 3\x00" + b"the words of a kept article " * 200


def _linked(data: Path, folder: Path, names=("custody_log.db", "law.db")) -> list[Path]:
    """Each store of ``data`` as a link to a real file in ``folder``, one of them with a log beside it."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for name in names:
        real = folder / ("real_" + name)
        real.write_bytes(WORDS)
        (data / name).unlink(missing_ok=True)
        (data / name).symlink_to(real)
        out.append(real)
    log = folder / "real_law.db-wal"
    log.write_bytes(WORDS)
    return [*out, log]


def _venv(app: Path) -> Path:
    (app / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    (app / ".venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    return app / ".venv"


@posix_only
@pytest.mark.parametrize("wipe", [False, True], ids=["kept", "wiped"])
@pytest.mark.parametrize("where", ["stores", ".venv/stores"])
def test_what_a_link_leads_to_in_the_app_folder_stays_and_is_named(place, where, wipe):  # noqa: F811
    top, app, data = place
    _venv(app)
    real = _linked(data, app / where)
    res, log = _uninstall(top, app, None, folder=True, wipe=wipe)
    assert all(p.read_bytes() == WORDS for p in real), log
    assert not (app / "install.sh").exists() and "uninstall watcher done" in log, log
    for p in real[:2]:
        assert {"what": "linked", "path": str(p), "wiped": False} in res["kept_inside"], res
        assert f"Your data at {p} is inside the app folder and is kept" in res["note"], res["note"]
    if where == "stores":
        assert not (app / ".venv").exists() and log.count("kept the file or folder of your data that a link leads to,") == 2, log
    else:
        assert "The virtualenv" in res["note"] and (app / ".venv" / "bin").exists(), log
    if wipe:
        assert not data.exists() or not os.path.lexists(data / "law.db"), log
        assert "what they pointed to is still there" in log and "THE ERASE MAY BE INCOMPLETE" in log, log


@posix_only
@pytest.mark.parametrize("wipe", [False, True], ids=["kept", "wiped"])
def test_a_kept_migration_copy_that_is_a_link_leads_to_a_file_that_stays(place, wipe):  # noqa: F811
    """Two folders down (row 1623's copy): the log said "still at" for a file that went with the app folder."""
    top, app, data = place
    real = app / "own" / "copy.db"
    real.parent.mkdir()
    real.write_bytes(WORDS)
    stamp = "20260101T000000Z"
    link = data / "backups" / f"pre-country-form-{stamp}" / f"open_omniscience.pre-country-form-{stamp}-0123abcd.db"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    res, log = _uninstall(top, app, None, folder=True, wipe=wipe)
    assert real.read_bytes() == WORDS and not (app / "install.sh").exists(), log
    assert {"what": "linked", "path": str(real), "wiped": False} in res["kept_inside"], res


@posix_only
def test_without_the_app_folder_the_venv_stays_for_it(place):  # noqa: F811
    top, app, data = place
    _venv(app)
    real = _linked(data, app / ".venv" / "stores")
    res, log = _uninstall(top, app, None, folder=False, wipe=False)
    assert all(p.read_bytes() == WORDS for p in real), log
    assert res["note"].startswith(U.NOTE_NOTHING_WILL_BE_REMOVED) and "some of your data is inside it" in res["note"], res["note"]


@pytest.fixture
def plan(tmp_path, monkeypatch):
    """The plan for an install and a data folder of the test's own; the library is a real file in that data folder."""
    from tests._app_install import mark_app_install

    top = Path(os.path.realpath(tmp_path))
    app, data = mark_app_install(top / "Open-Omniscience"), top / "data"
    data.mkdir()
    (data / "open_omniscience.db").write_bytes(WORDS)
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    monkeypatch.setattr(U, "_launcher_paths", lambda: [])
    monkeypatch.setattr(U, "_interpreter_folders", lambda: [])
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: data / "open_omniscience.db")

    def ask(**kw) -> dict:
        return U.plan_uninstall(app, **{"remove_folder": True, **kw})

    return app, data, ask


def _kept(plan: dict) -> list[str]:
    return [k["path"] for k in plan["kept_inside"] if k["what"] == "linked"]


@posix_only
@pytest.mark.parametrize("wipe", [False, True])
def test_every_store_key_and_folder_of_the_app_is_looked_at(plan, wipe):
    app, data, ask = plan
    names = ["custody_log.db", "anchors.db", "wiki.db", "law.db", "osm.db", "medical.db", "corpus", "keys/custody_ed25519.pem"]
    (data / "keys").mkdir()
    (app / "own").mkdir()
    for n in names:
        real = app / "own" / n.replace("/", "_")
        real.mkdir() if n == "corpus" else real.write_bytes(WORDS)
        (data / n).symlink_to(real)
    (data / "mine.txt").symlink_to(app / "install.sh")       # not a name of the app's: the app folder goes as it is
    (data / "triage").symlink_to(app / "nothing-there")        # nothing is there to keep
    assert sorted(_kept(ask(wipe_data=wipe))) == sorted(str(app / "own" / n.replace("/", "_")) for n in names)


@posix_only
def test_a_place_outside_the_app_folder_or_in_the_data_folder_is_not_named(plan, tmp_path):
    _app, data, ask = plan
    (data / "sub").mkdir()
    _linked(data, tmp_path / "outside", ("custody_log.db",))
    _linked(data, data / "sub", ("law.db",))
    got = ask()
    assert _kept(got) == [] and got["kept_inside"] == [], got["kept_inside"]


@posix_only
def test_a_link_to_a_link_and_a_link_to_the_app_folder_itself(plan):
    app, data, ask = plan
    real, *_ = _linked(app, app / "own", ("law.db",))
    (data / "law.db").symlink_to(app / "law.db")
    assert _kept(ask()) == [str(real)]
    (data / "corpus").symlink_to(app)
    assert ask()["app_folder_kept"] is True


@posix_only
@pytest.mark.parametrize("wipe", [False, True])
@pytest.mark.parametrize("where", ["own", ".venv/own"])
def test_what_lies_beside_the_library_is_kept_too(plan, monkeypatch, wipe, where):
    """The natural layout: every store moved to one folder. Only the library has rules of its own there."""
    app, data, ask = plan
    _venv(app)
    real = _linked(data, app / where, ("law.db",))[0]
    lib = app / where / "library.db"
    lib.write_bytes(WORDS)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **_k: lib)
    got = ask(wipe_data=wipe)
    if where == "own":
        assert _kept(got) == ([str(real)] if wipe else []) and (wipe or str(real.parent) in [k["path"] for k in got["kept_inside"]]), got["kept_inside"]
    assert got["venv"] == (None if where != "own" else str(app / ".venv")), got


@posix_only
@pytest.mark.parametrize("ticked", [False, True])
@pytest.mark.parametrize("where", ["own", ".venv/own"])
def test_a_secure_uninstall_keeps_what_lies_beside_a_linked_library(place, ticked, where):  # noqa: F811
    top, app, data = place
    _venv(app)
    real = _linked(data, app / where)
    lib = app / where / "library.db"
    lib.touch()
    (data / "open_omniscience.db").symlink_to(lib)
    res, log = _uninstall(top, app, None, folder=True, wipe=True, tick=lib if ticked else None)
    assert all(p.read_bytes() == WORDS for p in real) and lib.exists() is not ticked, log
    assert all(f"Your data at {p} is inside the app folder and is kept" in res["note"] for p in real[:2]), res["note"]


@posix_only
def test_links_in_a_linked_folder_and_the_links_on_the_way_are_known(plan):
    app, data, ask = plan
    (app / "c").mkdir()
    (app / "parts").mkdir()
    (app / "parts" / "a").write_bytes(WORDS)
    (app / "c" / "a").symlink_to(app / "parts" / "a")
    (data / "corpus").symlink_to(app / "c")
    (app / "parts" / "law").write_bytes(WORDS)
    (app / "hop.db").symlink_to(app / "parts" / "law")
    (data / "law.db").symlink_to(app / "hop.db")
    got = ask()
    assert sorted(_kept(got)) == [str(app / "c"), str(app / "parts" / "a"), str(app / "parts" / "law")]
    assert "hop.db" in [n[0] for n in got["linked_names"]]


@posix_only
def test_more_links_than_threads_are_all_looked_at(plan, tmp_path):
    app, data, ask = plan
    (tmp_path / "other-name").symlink_to(app.parent)
    (app / "own").mkdir()
    (data / "corpus").mkdir()
    for i in range(K._ASKERS + 5):
        (app / "own" / str(i)).write_bytes(b"x")
        (data / "corpus" / str(i)).symlink_to(tmp_path / "other-name" / app.name / "own" / str(i))
        (data / "corpus" / f"gone{i}").symlink_to(app / "own" / f"gone{i}")
    assert len(_kept(ask())) == K._ASKERS + 5


@posix_only
@pytest.mark.parametrize("wipe", [False, True])
@pytest.mark.parametrize("inside", [False, True])
def test_a_drive_that_does_not_answer_never_holds_the_plan(plan, monkeypatch, tmp_path, inside, wipe):
    """A link that names a place in the app folder and does not answer: both stay whole, and the reason is the true one."""
    app, data, ask = plan
    _venv(app)
    away = tmp_path / "away"
    away.mkdir()
    (app / "x").symlink_to(away)
    (data / "law.db").symlink_to((app / "x" if inside else away) / "law.db")
    held = threading.Event()
    monkeypatch.setattr("src.safety.crypto_erase._BOOK_ANSWER_S", 0.3)
    monkeypatch.setattr(K, "_look", lambda link, *a, **k: held.wait(30) if link.endswith("law.db") else [])
    try:
        start = time.monotonic()
        got = ask(wipe_data=wipe)
        assert time.monotonic() - start < 10
    finally:
        held.set()
    if not inside:
        assert got["app_folder"] == str(app) and got["venv"] == str(app / ".venv"), got
        return
    assert got["app_folder"] is None and got["venv"] is None and got["app_folder_refused"] == {"path": str(app), "why": "links_unread"}, got
    assert {"path": str(app / ".venv"), "why": "links_unread"} in got["boundary_kept"] and got["kept_inside"] == [], got
    seen: list = []
    monkeypatch.setattr(U, "_linked_into", lambda *_a, **_k: None)
    res = U.request_uninstall(confirm=True, src_dir=app, remove_folder=True, wipe_data=False, _spawn=lambda p, _pid: seen.append(p),
                              _arm_shutdown=lambda: None)
    assert seen == [] and res["note"].count("the links in your data folder could not all be checked") == 2, res["note"]


@posix_only
def test_when_a_data_folder_cannot_be_read_the_app_folder_and_its_venv_stay(plan, monkeypatch):
    app, _data, ask = plan
    _venv(app)
    monkeypatch.setattr(K, "_links", lambda *_a: (_ for _ in ()).throw(OSError(5, "played")))
    got = ask()
    assert got["app_folder"] is None and got["venv"] is None and got["venv_boundary"] == str(app / ".venv"), got


@posix_only
@pytest.mark.parametrize("handles", [True, False])
def test_the_watcher_keeps_a_log_made_after_the_plan(plan, tmp_path, handles, monkeypatch):
    app, data, ask = plan
    real = _linked(data, app / "own", ("law.db",))[0]
    Path(f"{real}-wal").unlink()
    if not handles:
        monkeypatch.setattr(U, "_folder_handles", lambda: False)
    got = ask()
    assert got["app_folder_kept"] is not handles
    Path(f"{real}-journal").write_bytes(WORDS)
    (app / "own" / "other.txt").write_text("x", encoding="utf-8")
    (tmp_path / "home").mkdir()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    payload = with_app_ident({"files": [], "venv": got["venv"], "app_folder": got["app_folder"], "audit_log": str(tmp_path / "audit.log"),
                              "keep_dirs": U._keep_dirs(got), "linked_names": got["linked_names"]})
    src = U._WATCHER_SRC if handles else "import os as _os\n_os.supports_fd = set()\n" + U._WATCHER_SRC
    subprocess.run([sys.executable, watcher_file(src), str(dead.pid)], input=(json.dumps(payload) + "\n").encode("ascii"), timeout=120,
                   check=True, env={**os.environ, "HOME": str(tmp_path / "home")})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert real.read_bytes() == Path(f"{real}-journal").read_bytes() == WORDS, text
    assert (app / "own" / "other.txt").exists() is not handles, text


def test_the_page_says_it_where_the_question_is_asked():
    body = function_source(read_static("app-backup.js"), "_uninstallLibraryParts")
    assert 'k.what === "linked"' in body and U.NOTE_KEPT_INSIDE["linked"] in body
    assert read_static("app-backup.js").count(f'links_unread: "{U.NOTE_LINKS_UNREAD}"') == 2
    assert U.NOTE_KEPT_INSIDE["linked"] == U.NOTE_KEPT_INSIDE["data"], "one sentence, translated already"


@posix_only
@pytest.mark.parametrize("where", ["own", ".venv/own"])
def test_the_logs_of_a_library_that_is_erased_are_never_said_to_be_kept(place, where):  # noqa: F811
    """The library moved with its logs, a link for each: they share the library's fate, and a .venv does not stay for them."""
    top, app, data = place
    _venv(app)
    (app / where).mkdir(parents=True)
    lib = app / where / "lib.db"
    lib.touch()
    for side in ("", "-wal", "-shm"):
        (data / f"open_omniscience.db{side}").symlink_to(f"{lib}{side}")
    res, log = _uninstall(top, app, None, folder=True, wipe=True, tick=lib)
    assert "is inside the app folder and is kept" not in res["note"] and res["kept_inside"] == [], res["note"]
    assert not (app / ".venv").exists() and not lib.exists(), log


@posix_only
def test_a_kept_folder_whose_library_is_erased_says_so(place):  # noqa: F811
    top, app, data = place
    (app / "own").mkdir()
    lib = app / "own" / "lib.db"
    lib.touch()
    (app / "own" / "note").write_bytes(WORDS)
    (data / "open_omniscience.db").symlink_to(lib)
    (data / "backups").symlink_to(app / "own")
    res, log = _uninstall(top, app, None, folder=True, wipe=True, tick=lib)
    assert {"what": "linked", "path": str(app / "own"), "wiped": False, "library_erased": True} in res["kept_inside"], res
    assert "except your library file, which is erased" in res["note"] and (app / "own" / "note").exists() and not lib.exists(), log


@posix_only
def test_one_link_that_cannot_be_read_hides_no_other(plan, monkeypatch, tmp_path):
    app, data, ask = plan
    outside = tmp_path / "outside"
    outside.mkdir()
    (app / "parts").mkdir()
    (app / "parts" / "a").write_bytes(WORDS)
    (outside / "a").symlink_to(app / "parts" / "a")
    (outside / "z").symlink_to(tmp_path / "closed")
    (data / "corpus").symlink_to(outside)
    real = K._look

    def look(link, **kw):
        if link.endswith("/z"):
            raise PermissionError(13, "played")
        return real(link, **kw)

    monkeypatch.setattr(K, "_look", look)
    assert _kept(ask()) == [str(app / "parts" / "a")]


@posix_only
def test_a_link_that_was_never_asked_keeps_everything(plan, monkeypatch, tmp_path):
    """Two links share a thread, and the first one's drive does not answer: nothing is known of the second."""
    app, data, ask = plan
    (data / "anchors.db").symlink_to(tmp_path / "away" / "x")
    _linked(data, tmp_path / "outside", ("law.db",))
    held = threading.Event()
    monkeypatch.setattr("src.safety.crypto_erase._BOOK_ANSWER_S", 0.3)
    monkeypatch.setattr(K, "_ASKERS", 1)
    monkeypatch.setattr(K, "_look", lambda *_a, **_k: held.wait(30))
    try:
        assert ask()["app_folder_refused"] == {"path": str(app), "why": "links_unread"}
    finally:
        held.set()


@posix_only
def test_a_link_on_the_way_in_the_venv_keeps_the_venv(plan):
    app, data, ask = plan
    real = _linked(app, app / "own", ("law.db",))[0]
    (app / "law.db").unlink()
    (_venv(app) / "l").symlink_to(real)
    (data / "law.db").symlink_to(app / ".venv" / "l")
    assert ask()["venv_data"] == ask(remove_folder=False)["venv_data"] == str(app / ".venv")
