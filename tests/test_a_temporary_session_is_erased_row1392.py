"""Row 1392: a temporary session (``--ephemeral``) is erased however it ends, says where its data is, and never reaches the person's own library.

Audit: closing the terminal left the folder, a stop signal to the launcher left the folder and a running server, and "RAM-only" was a folder on the disk. The endings here
are real ones: a real launcher with a real server, stopped, hung up on and killed.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from src.safety import ephemeral, other_servers
from src.safety.process_owner import machine_tag, owner_record
from tests.os_scope import scope_os_path
from tests.test_a_wipe_ends_the_other_servers_row1493 import _record_of

_ROOT = Path(__file__).resolve().parents[1]
_DEAD = {"pid": 4_000_000, "started": 1.0, "machine": machine_tag()}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    from src import paths

    for name in ("OO_DATA_DIR", "OO_AUDIT_DIR", "OO_AUDIT_EARLIER_DIR", "DATABASE_URL"):  # the launcher sets these for itself: put back after each test
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)
    yield
    paths._reset_erased_for_tests()


@pytest.fixture
def places(tmp_path, monkeypatch):
    """The two places a session can be in, both here."""
    disk, memory = tmp_path / "tmp", tmp_path / "shm"
    disk.mkdir()
    memory.mkdir()
    monkeypatch.setattr(ephemeral, "_SHM", memory)
    monkeypatch.setattr(ephemeral.tempfile, "gettempdir", lambda: str(disk))
    monkeypatch.setattr(ephemeral.tempfile, "tempdir", str(disk))
    monkeypatch.setattr(ephemeral, "_memory_folder", lambda: None)
    return disk, memory


# -- where it is ------------------------------------------------------------------------------------------------------


def test_it_is_in_memory_only_where_that_is_memory_and_there_is_room(monkeypatch):
    if not sys.platform.startswith("linux") or not os.path.ismount("/dev/shm"):
        assert ephemeral._memory_folder() is None
        return
    import shutil

    import psutil

    from src.scheduler import storage_guard

    gib = 1024**3
    monkeypatch.setattr(storage_guard, "disk_reserve_bytes", lambda total: gib)
    room = lambda free, avail: (  # noqa: E731
        monkeypatch.setattr(ephemeral.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(8 * gib, 0, free)),
        monkeypatch.setattr(psutil, "virtual_memory", lambda: type("M", (), {"available": avail})()),
    )
    room(2 * gib, 2 * gib)
    assert ephemeral._memory_folder() == Path("/dev/shm")
    room(2 * gib - 1, 8 * gib)
    assert ephemeral._memory_folder() is None, "collection would pause at once"
    room(8 * gib, 2 * gib - 1)
    assert ephemeral._memory_folder() is None, "a memory file system promises room the computer may not have"
    room(8 * gib, 8 * gib)
    monkeypatch.setattr(ephemeral, "_SHM", Path("/proc"))
    assert ephemeral._memory_folder() is None, "not a memory file system"


@pytest.mark.parametrize("in_memory", [True, False])
def test_the_first_line_says_which_and_never_promises_the_disk_is_not_touched(places, monkeypatch, capsys, in_memory):
    monkeypatch.setattr(ephemeral, "_memory_folder", lambda: places[1] if in_memory else None)
    seen: list[Path] = []
    monkeypatch.setattr(ephemeral._Child, "run", lambda self, argv, env: seen.append(Path(env["OO_DATA_DIR"]).parent))
    ephemeral.run([])
    out = capsys.readouterr().out.splitlines()
    assert ("in this computer's memory" in out[0]) is in_memory and ("on this computer's disk" in out[0]) is not in_memory
    assert ("uses swap" in out[0]) is in_memory and str(seen[0]) in out[0]
    assert seen[0].parent == places[1 if in_memory else 0] and not seen[0].exists() and out[-1] == "The temporary session was erased."


def test_its_temporary_files_are_overwritten_with_the_rest(places, monkeypatch):
    """A backup's working copy, a PDF's pages: made by the server, or by what it started, and left when that was killed."""
    from src.safety import crypto_erase

    root, _ = ephemeral._make()
    env = ephemeral._environment(root)
    code = "import os, tempfile; f, name = tempfile.mkstemp(prefix='oo-encbak-'); os.write(f, b'a private sentence' * 1000); print(name)"
    left = Path(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout.strip())
    assert left.is_relative_to(root)
    written, real = [], crypto_erase._rewrite_fd
    monkeypatch.setattr(crypto_erase, "_rewrite_fd", lambda fd, **k: (written.append(os.fstat(fd).st_ino), real(fd, **k))[1])
    ino = left.stat().st_ino
    assert ephemeral.erase(root) == [] and not root.exists()
    assert ino in written


@pytest.mark.parametrize("name", ["open_omniscience.csv", "my-backup/lib.oobak", "exports/a.json", "models/x.gguf", "../saved beside.txt"])
def test_what_the_person_saved_in_it_is_overwritten_too(places, monkeypatch, name):
    """The erase leaves an entry that is not the app's own. Here the whole folder is the session's: it was deleted unwritten, and the last line still said "erased"."""
    from src.safety import crypto_erase

    root, _ = ephemeral._make()
    saved = Path(os.path.normpath(root / "data" / name))
    saved.parent.mkdir(exist_ok=True)
    saved.write_bytes(b"a private sentence" * 1000)
    written, real, ino = [], crypto_erase._rewrite_fd, saved.stat().st_ino
    monkeypatch.setattr(crypto_erase, "_rewrite_fd", lambda fd, **k: (written.append(os.fstat(fd).st_ino), real(fd, **k))[1])
    assert ephemeral.erase(root) == [] and not root.exists()
    assert ino in written


@pytest.mark.parametrize("told_by", ["the mount table", "the device number"])
def test_what_is_attached_inside_it_is_left_alone(places, monkeypatch, told_by):
    """A drive or a folder mounted below the session's folder is not the session's: what is in it was deleted."""
    from src.safety import crypto_erase

    root, _ = ephemeral._make()
    at = root / "data" / "mine" / "drive"
    at.mkdir(parents=True)
    (at / "photo.jpg").write_bytes(b"not the session's")
    (at.parent / "note.txt").write_text("the session's", encoding="utf-8")
    if told_by == "the mount table":
        monkeypatch.setattr(crypto_erase, "_mounts_below", lambda base: frozenset({at} if at.is_relative_to(base) else ()))
    else:  # macOS, Windows
        monkeypatch.setattr(crypto_erase, "_mounts_below", lambda base: frozenset())
        monkeypatch.setattr(crypto_erase, "quick_crypto_erase", lambda **_k: {})  # it tells the drive by its own look at the device number
        scope_os_path(monkeypatch, ephemeral, ismount=lambda p: os.fspath(p) == str(at))
    short = ephemeral.erase(root)
    assert (at / "photo.jpg").read_bytes() == b"not the session's" and [p for p in root.rglob("*") if p.is_file()] == [root / ephemeral.MARK, at / "photo.jpg"]
    assert short == [f"something attached inside its folder was left as it is ({at}): detach it before you remove {root}"]


@pytest.mark.parametrize("form", [{"deleted": True}, {"deleted": True, "form": "unknown"}, {"separate": {"wiki.db": "plain"}}])
def test_a_wipe_that_was_cut_in_the_session_is_said(places, form):
    """The server was killed while its wipe overwrote the deleted library: the last line said "erased"."""
    from src.safety import wipe_marker

    root, _ = ephemeral._make()
    (root / "data" / wipe_marker.MARKER_NAME).write_text(json.dumps({"v": 1} | form), encoding="utf-8")
    assert ephemeral.erase(root) == ["a database of it was deleted by an emergency wipe that was cut, without being overwritten in full"] and not root.exists()


@pytest.mark.parametrize(("state", "reason", "deleted", "said"), [
    ("overwritten", None, True, []),
    ("partially_overwritten", "stopped", True, ["wiki.db was deleted without being overwritten in full"]),
    ("overwritten", "grew", True, ["wiki.db was deleted without being overwritten in full"]),
    ("not_overwritten", None, False, ["wiki.db could not be deleted"]),
])
def test_a_separate_database_that_was_not_overwritten_in_full_is_said(places, monkeypatch, state, reason, deleted, said):
    """Row 1610: they have a list of their own in the report, and the last line said "erased"."""
    from src.safety import crypto_erase

    root, _ = ephemeral._make()
    monkeypatch.setattr(crypto_erase, "quick_crypto_erase", lambda **_k: {"separate_stores": [{"store": "wiki.db", "state": state, "reason": reason, "deleted": deleted}]})
    assert ephemeral.erase(root) == said and not root.exists()


def test_an_erase_that_was_cut_is_said_by_the_next_one(places, monkeypatch):
    from src.safety import crypto_erase

    def cut(**_k: object) -> dict:
        (root / "data" / "open_omniscience.db").unlink()
        raise KeyboardInterrupt

    root = _session(places[0], "s", _DEAD)
    with monkeypatch.context() as m:
        m.setattr(crypto_erase, "quick_crypto_erase", cut)
        with pytest.raises(KeyboardInterrupt):
            ephemeral.erase(root)
    assert ephemeral.sweep() == [(root, ["an earlier erase of it was cut: files that one had deleted may not have been overwritten in full"])] and not root.exists()


@pytest.mark.parametrize("name", ["data", "logs"])
def test_a_folder_of_the_session_that_was_moved_elsewhere_is_not_entered(places, tmp_path, name):
    """Moved to a larger disk, with a link in its place: the erase enters the folder it is given, link or not."""
    root, _ = ephemeral._make()
    there = tmp_path / "larger disk"
    (root / name).rename(there)
    (there / "open_omniscience.db").write_bytes(b"S" * 9000)
    (there / "api.log").write_text("a line", encoding="utf-8")
    try:
        (root / name).symlink_to(there, target_is_directory=True)
    except OSError:
        pytest.skip("no links here")
    assert ephemeral.erase(root) == [f"{root / name} had been replaced by a link: what is behind it ({os.path.realpath(there)}) was left as it is"] and not root.exists()
    assert (there / "open_omniscience.db").read_bytes() == b"S" * 9000 and (there / "api.log").read_text(encoding="utf-8") == "a line"


def test_a_saved_file_that_could_not_be_overwritten_is_said(places, monkeypatch):
    from src.safety import crypto_erase

    root, _ = ephemeral._make()
    (root / "data" / "mine.csv").write_text("a private sentence", encoding="utf-8")
    monkeypatch.setattr(crypto_erase, "quick_crypto_erase", lambda **_k: {})
    monkeypatch.setattr(crypto_erase, "_overwrite", lambda *_a, **_k: False)
    assert ephemeral.erase(root) == ["other files in its folder deleted without being overwritten in full: 1"] and not root.exists()


# -- what it reaches --------------------------------------------------------------------------------------------------


def test_nothing_in_the_environment_leads_it_to_the_library_of_the_person(places, monkeypatch):
    for name, value in (("DATABASE_URL", "sqlite:////home/me/library.db"), ("OO_DATA_VOLUME_ID", "abc"), ("OO_COLUMNAR_DIR", "/home/me/figures"),
                        ("OO_AUDIT_DIR", "/home/me/logs"), ("OO_AUDIT_EARLIER_DIR", "/home/me/logs"), ("OO_DATA_DIR", "/home/me/data"), ("OO_PORT", "8123")):
        monkeypatch.setenv(name, value)
    root, _ = ephemeral._make()
    env = ephemeral._environment(root)
    assert [k for k, v in env.items() if "/home/me" in v and k.startswith(("OO_", "DATABASE"))] == [] and "OO_DATA_VOLUME_ID" not in env
    assert env["OO_DATA_DIR"] == str(root / "data") and env["OO_AUDIT_DIR"] == env["OO_AUDIT_EARLIER_DIR"] == str(root / "logs")
    assert env["OO_PORT"] == "8123" and env["OO_EPHEMERAL"] == "0"
    assert {env[k] for k in ("TMPDIR", "TEMP", "TMP", "SQLITE_TMPDIR")} == {str(root / "data" / ".oo_tmp")} and (root / "data" / ".oo_tmp").is_dir()
    if os.name != "nt":
        assert root.stat().st_mode & 0o077 == 0


def _session(parent: Path, name: str, launcher: object, *, servers: object = None) -> Path:
    root = parent / (ephemeral.PREFIX + name)
    (root / "data" / "keys").mkdir(parents=True)
    (root / "logs").mkdir()
    root.chmod(0o700)
    (root / "data" / "open_omniscience.db").write_bytes(b"S" * 9000)
    (root / "logs" / "api.log").write_text("a line", encoding="utf-8")
    if launcher is not None:
        (root / ephemeral.MARK).write_text(json.dumps({"v": 1, "launcher": launcher}), encoding="utf-8")
    if servers is not None:
        (root / "data" / other_servers.FOLDER).mkdir()
        (root / "data" / other_servers.FOLDER / "1.json").write_text(json.dumps(servers), encoding="utf-8")
    return root


def test_the_next_session_erases_what_an_earlier_one_left_and_nothing_else(places):
    disk, memory = places
    host = owner_record()["host"]
    dead = _DEAD | {"host": host}
    left = [_session(disk, "a", dead), _session(memory, "b", dead, servers=dead)]
    runs = _record_of(os.getppid())
    cannot_tell = _session(disk, "elsewhere", dead | {"host": "another-computer"})
    its_server = _session(disk, "a renamed computer", dead, servers=dead | {"host": "its-name-before"})
    kept = [_session(disk, "running", runs), _session(disk, "no-mark", None), cannot_tell, its_server,
            _session(disk, "its server runs", dead, servers=runs)]
    if os.name != "nt":
        kept.append(_session(disk, "open to others", dead))
        kept[-1].chmod(0o755)
    mine = _session(disk, "x", dead)
    mine = mine.rename(disk / "my-folder")
    done = ephemeral.sweep()
    said = dict(done)
    assert all("cannot be told" in said[r][0] and str(r) in said.pop(r)[0] for r in (cannot_tell, its_server))
    assert sorted(said) == sorted(left) and all(short == [] for short in said.values())
    assert not any(r.exists() for r in left)
    assert all((r / "data" / "open_omniscience.db").exists() for r in [*kept, mine])


def test_a_link_of_that_name_is_not_followed(places, tmp_path):
    target = _session(tmp_path, "target", _DEAD | {"host": owner_record()["host"]})
    try:
        (places[0] / (ephemeral.PREFIX + "link")).symlink_to(target)
    except OSError:
        pytest.skip("no links here")
    assert ephemeral.sweep() == [] and (target / "data" / "open_omniscience.db").exists()


def test_what_the_erase_fell_short_of_is_said(places, monkeypatch, capsys):
    monkeypatch.setattr(ephemeral._Child, "run", lambda self, argv, env: None)
    monkeypatch.setattr(other_servers, "end_others", lambda base: {"ended": 0, "left": ["77"]})
    ephemeral.run([])
    assert capsys.readouterr().out.splitlines()[-1] == "THE ERASE MAY BE INCOMPLETE: another copy of the app may still be running on it (process 77)."
    monkeypatch.undo()


@pytest.mark.parametrize(("report", "words"), [
    ({"plaintext_store": {"state": "first_page", "reason": "disk_reserve", "deleted": True}}, "its unencrypted database was deleted without being overwritten in full"),
    ({"plaintext_store": {"state": "overwritten", "deleted": False}}, "its unencrypted database could not be deleted"),
    ({"copies_not_overwritten": {"backup": 2}, "corpus_segments": {"left": 1}}, "database files not overwritten in full: 3"),
    ({"audit_logs": {"left": ["x.log"]}}, "log files not overwritten or not deleted"),
    ({"other_holder": "held"}, "another program had its database open"),
    ({"other_holder": "unknown"}, "it could not be checked whether another program had its database open" if os.name == "posix" else None),
    ({"plaintext_store": {"state": "overwritten", "deleted": True}, "corpus_segments": {"left": 0}, "audit_logs": {"left": [], "overwritten": 2}}, None),
])
def test_a_database_that_was_not_overwritten_is_said(places, monkeypatch, report, words):
    from src.safety import crypto_erase

    root = _session(places[0], "s", _DEAD | {"host": owner_record()["host"]})
    monkeypatch.setattr(crypto_erase, "quick_crypto_erase", lambda **_k: report)
    assert ephemeral.erase(root) == ([words] if words else [])


def test_the_variable_alone_never_makes_a_server_erase_anything(places, monkeypatch, tmp_path):
    root = _session(places[0], "s", _DEAD | {"host": owner_record()["host"]})
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "library"))
    assert not ephemeral.watch_the_launcher(), "no session"
    monkeypatch.setenv(ephemeral.ENV_ROOT, str(root))
    assert not ephemeral.watch_the_launcher(), "the server's data folder is another one"
    monkeypatch.setenv(ephemeral.ENV_ROOT, str(tmp_path))
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    assert not ephemeral.watch_the_launcher(), "not a session's folder"


_SERVER = """
import sys
from src.safety import ephemeral
ephemeral.hold_the_session()
print("goes on")
"""


def test_a_session_whose_launcher_is_gone_is_offline_before_it_is_erased(places, monkeypatch):
    import src.ingest as ingest
    import src.safety as safety
    from src.api import control_lane
    from src.safety import children, shutdown

    root = _session(places[0], "a", {"pid": 4_000_000, "started": 1.0})
    seen: list[object] = []
    monkeypatch.setattr(ephemeral, "_launcher_gone", lambda _root: True)
    monkeypatch.setattr(safety, "panic_wipe", lambda *, confirm: seen.append((ingest.kill_switch_active(), children._NO_MORE.is_set())))
    monkeypatch.setattr(ephemeral, "erase", lambda _root: seen.append("erased"))
    monkeypatch.setattr(shutdown, "request_shutdown", lambda **_k: seen.append("closed"))
    monkeypatch.setattr(control_lane, "erase_first", lambda fn: fn())
    ingest.clear_kill_switch()
    ephemeral._watch(root)
    assert seen == [(True, True), "erased", "closed"]


def _server_of(root: Path, **more: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", _SERVER], env=ephemeral._environment(root) | {"PYTHONPATH": str(_ROOT)} | more, cwd=_ROOT, capture_output=True, text=True, timeout=60)


def test_a_server_whose_session_was_erased_before_it_came_up_ends_and_makes_nothing(places):
    root, _ = ephemeral._make()
    assert "goes on" in _server_of(root).stdout and (root / "data" / other_servers.FOLDER).is_dir()
    assert ephemeral.erase(root) == [] and not root.exists()
    run = _server_of(root)
    assert run.returncode != 0 and "is over" in run.stderr and "goes on" not in run.stdout and not root.exists()
    assert "goes on" in _server_of(root, OO_DATA_DIR=str(root.parent / "other")).stdout, "a variable from elsewhere changes nothing"


def test_the_program_asks_that_before_it_loads_anything_else():
    first = [n for n in (_ROOT / "src/api/main.py").read_text(encoding="utf-8").splitlines() if n.startswith(("import src", "from src"))][0]
    assert first.startswith("import src.api._panic_precheck")
    assert (_ROOT / "src/api/_panic_precheck.py").read_text(encoding="utf-8").rstrip().endswith("\nserver_of_a_temporary_session()")


# -- how it ends ------------------------------------------------------------------------------------------------------


class _Launcher:
    def __init__(self, tmp_path: Path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.places = tmp_path / "tmp"
        self.places.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
        env |= {"OO_PORT": str(self.port), "OO_AUTOSEED": "0", "OO_LLM_AUTOSTART": "0", "OO_STORAGE_GUARD": "0", "OO_DB_PLAINTEXT": "1", "OO_DATA_DIR": str(tmp_path / "library"),
                "OO_AUDIT_DIR": str(tmp_path / "logs"), "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "TMPDIR": str(self.places), "TEMP": str(self.places), "TMP": str(self.places),
                "PYTHONPATH": str(_ROOT), "HOME": str(tmp_path)}
        # The program itself, as the installed command starts it. The session is on the disk here, so nothing of a test is ever left in this computer's memory.
        script = tmp_path / "open-omniscience"
        script.write_text("import sys\nfrom src.safety import ephemeral\nephemeral._memory_folder = lambda: None\nfrom src.api.main import main\nsys.exit(main())\n", encoding="utf-8")
        self.out = (tmp_path / "out.txt").open("w+", encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, str(script), "--ephemeral"], env=env, cwd=_ROOT, stdout=self.out, stderr=self.out, start_new_session=os.name != "nt")
        deadline = time.monotonic() + 180
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/system/lock-state", timeout=30) as r:  # noqa: S310 - this computer
                    assert r.status == 200
                break
            except OSError:
                assert self.process.poll() is None and time.monotonic() < deadline, self.said()
                time.sleep(0.2)
        (self.root,) = [p for p in self.places.iterdir() if p.name.startswith(ephemeral.PREFIX)]
        (record,) = list((self.root / "data" / other_servers.FOLDER).iterdir())
        self.server = int(other_servers._number(record))
        assert (self.root / "logs" / "api.log").exists() and not (tmp_path / "library").exists() and not (tmp_path / "logs").exists()

    def said(self) -> str:
        return Path(self.out.name).read_text(encoding="utf-8", errors="replace")

    def close(self) -> None:
        import psutil

        for pid in (self.process.pid, getattr(self, "server", 0)):
            if pid and psutil.pid_exists(pid):
                with contextlib.suppress(psutil.Error):
                    psutil.Process(pid).kill()
        self.process.wait(30)
        self.out.close()


def _gone(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.skipif(os.name == "nt", reason="these signals are not there")
@pytest.mark.parametrize("how", ["a stop signal to the launcher", "the terminal closed", "Ctrl-C to both", "Ctrl-C to the launcher only", "the launcher killed", "the server killed"])
def test_it_is_erased_however_it_ends(tmp_path, how):
    launcher = _Launcher(tmp_path)
    try:
        if how == "a stop signal to the launcher":
            launcher.process.send_signal(signal.SIGTERM)
        elif how == "the terminal closed":
            os.killpg(launcher.process.pid, signal.SIGHUP)
        elif how == "Ctrl-C to both":
            os.killpg(launcher.process.pid, signal.SIGINT)
        elif how == "Ctrl-C to the launcher only":
            launcher.process.send_signal(signal.SIGINT)
        elif how == "the launcher killed":
            launcher.process.kill()
        else:
            os.kill(launcher.server, signal.SIGKILL)
        launcher.process.wait(90)
        deadline = time.monotonic() + 60
        while not (_gone(launcher.server) and not launcher.root.exists()):
            assert time.monotonic() < deadline, (how, _gone(launcher.server), sorted(str(p) for p in launcher.root.rglob("*")), launcher.said()[-3000:])
            time.sleep(0.2)
        time.sleep(0.5)
        assert [p for p in launcher.places.iterdir() if p.name.startswith(ephemeral.PREFIX)] == []
        assert not (tmp_path / "library").exists() and not (tmp_path / "logs").exists(), "the person's own folders are never made, let alone written into"
        if how != "the launcher killed":
            assert "The temporary session was erased." in launcher.said() and "INCOMPLETE" not in launcher.said()
    finally:
        launcher.close()
