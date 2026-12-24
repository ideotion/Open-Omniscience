"""
The app's requests carry no login the person saved for other programs (row 1534).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``requests`` looks in ``~/.netrc`` for the host of each request that has no login of its own, and again at each redirect, and sends
what it finds; a ``default`` entry there matches every host. The two session kinds the app fetches through (``EthicalFetcher``'s and
``GuardedSession``) are driven here for real, first request and redirect, connecting directly and in protected mode, over an adapter
that answers in memory: what the adapter is handed is what would be sent. ``test_the_control...`` shows a plain session failing the
same check. The programs the app starts are covered by the environment they are given.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import os
import re
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests
from requests.adapters import BaseAdapter

from src.ingest import EthicalFetcher, NoSavedLoginSession, clear_kill_switch
from src.llm import model_store
from src.safety import fetcher as safety_fetcher

ROOT = Path(__file__).resolve().parents[1]
A, B = "https://a.example", "https://b.example"
_FILES = {
    "named": "machine a.example login person password NETRC-SECRET\nmachine b.example login person password NETRC-SECRET\n",
    "default": "default login person password NETRC-SECRET\n",
}
_MODES = {"direct": "transparent", "protected": "protected"}


class _Memory(BaseAdapter):
    """Answers in memory and keeps each request it is handed with its ``proxies`` and ``verify``. ``/start`` leads to b.example."""

    def __init__(self):
        super().__init__()
        self.sent: list[tuple[requests.PreparedRequest, dict, object]] = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        self.sent.append((request.copy(), dict(proxies or {}), verify))
        resp = requests.Response()
        resp.status_code = 200
        body = b"<html><body><p>A plain page.</p></body></html>"
        resp.headers["Content-Type"] = "text/html"
        if request.url.endswith("/robots.txt"):
            resp.headers["Content-Type"], body = "text/plain", b"User-agent: *\nAllow: /\n"
        elif request.url.endswith("/start"):
            resp.status_code, resp.headers["Location"], body = 302, f"{B}/page", b""
        elif request.url.endswith("/start-here"):
            resp.status_code, resp.headers["Location"], body = 302, f"{A}/page", b""
        resp.raw, resp.url, resp.request, resp.encoding = io.BytesIO(body), request.url, request, "utf-8"
        return resp

    def close(self):
        pass

    def logins(self) -> dict[str, str | None]:
        return {r.url: r.headers.get("Authorization") for r, _p, _v in self.sent}


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _mount(session: requests.Session) -> _Memory:
    memory = _Memory()
    session.mount("https://", memory)
    session.mount("http://", memory)
    return memory


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    clear_kill_switch()
    for var in [v for v in os.environ if v.lower().endswith("_proxy") or v in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(params=["home", "NETRC"])
def saved(request, tmp_path, monkeypatch):
    """Writes a login file where the library finds it: in the home folder, or where ``NETRC`` points."""

    def write(kind: str) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        path = home / ".netrc" if request.param == "home" else tmp_path / "logins"
        path.write_text(_FILES[kind], encoding="utf-8")
        path.chmod(0o600)
        if request.param == "home":
            monkeypatch.delenv("NETRC", raising=False)
        else:
            monkeypatch.setenv("NETRC", str(path))
        assert requests.utils.get_netrc_auth(f"{A}/page") == ("person", "NETRC-SECRET"), "the control: the library finds it"

    return write


def _connect(monkeypatch, mode, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OO_FETCH_MODE", _MODES[mode])
    monkeypatch.setenv("OO_HTTP_PROXY", "socks5h://127.0.0.1:9050")
    monkeypatch.delenv("OO_HTTP_PROXIES", raising=False)
    assert safety_fetcher.load_settings().is_protected == (mode == "protected")


def _guarded():
    session = safety_fetcher.guarded_session()
    return session, _mount(session), session.get


def _article(tmp_path):
    f: EthicalFetcher = safety_fetcher.make_fetcher(
        min_interval_s=0, retry_backoff_s=0, max_retries=0, robots_cache_path=tmp_path / "robots.json")
    f._resolve_cached = lambda host: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]  # type: ignore[method-assign]
    return f.session, _mount(f.session), f.fetch


def _way(kind, monkeypatch, mode, tmp_path):
    _connect(monkeypatch, mode, tmp_path)
    return _guarded() if kind == "guarded" else _article(tmp_path)


@pytest.mark.parametrize("entry", ["named", "default"])
def test_the_control_a_plain_session_sends_it_on_the_first_request_and_after_a_redirect(saved, entry):
    saved(entry)
    plain = requests.Session()
    memory = _mount(plain)
    plain.get(f"{A}/start")
    assert memory.logins() == {f"{A}/start": _basic("person", "NETRC-SECRET"), f"{B}/page": _basic("person", "NETRC-SECRET")}


@pytest.mark.parametrize("mode", list(_MODES))
@pytest.mark.parametrize("entry", ["named", "default"])
@pytest.mark.parametrize("kind", ["guarded", "article"])
def test_no_saved_login_is_sent_first_or_after_a_redirect(saved, tmp_path, monkeypatch, kind, entry, mode):
    """MUTATION TARGETS: ``prepare_request`` or ``rebuild_auth`` left to the library; a session built from ``requests.Session``."""
    saved(entry)
    session, memory, get = _way(kind, monkeypatch, mode, tmp_path)
    get(f"{A}/start")
    get(f"{A}/start-here")
    logins = memory.logins()
    assert {f"{A}/start", f"{B}/page", f"{A}/start-here", f"{A}/page"} <= set(logins)
    assert kind == "guarded" or f"{A}/robots.txt" in logins, "the robots read goes the same way"
    assert set(logins.values()) == {None}
    assert session.trust_env, "the system's proxy and certificate settings still count"
    for _r, proxies, _v in memory.sent:
        if mode == "protected":
            assert "socks5h://" in proxies["https"], "still through the protected mode's proxy"


@pytest.mark.parametrize("kind", ["guarded", "article"])
def test_a_login_in_the_address_is_still_sent_and_not_taken_to_another_host(saved, tmp_path, monkeypatch, kind):
    saved("default")
    _s, memory, get = _way(kind, monkeypatch, "direct", tmp_path)
    get("https://reader:own%40word@a.example/start")
    sent = {r.url.split("example")[1] + "|" + r.url.split("/")[2].split("@")[-1]: r.headers.get("Authorization") for r, _p, _v in memory.sent}
    assert sent["/start|a.example"] == _basic("reader", "own@word")
    assert sent["/page|b.example"] is None


def test_a_login_the_caller_gives_is_still_sent_and_stays_on_its_host(saved):
    saved("default")
    session = NoSavedLoginSession()
    memory = _mount(session)
    session.get(f"{A}/start", auth=("caller", "own"))
    session.get(f"{A}/start-here", headers={"Authorization": "Bearer own"})
    session.auth = ("session", "own")
    session.get(f"{A}/other")
    assert memory.logins() == {
        f"{A}/start": _basic("caller", "own"), f"{B}/page": None,
        f"{A}/start-here": "Bearer own", f"{A}/page": "Bearer own", f"{A}/other": _basic("session", "own"),
    }


@pytest.mark.parametrize("kind", ["guarded", "article"])
def test_the_systems_proxy_and_certificate_settings_still_count(saved, tmp_path, monkeypatch, kind):
    """MUTATION TARGET: ``trust_env = False``, which would also stop the login."""
    saved("default")
    bundle = tmp_path / "ca.pem"
    bundle.write_text("", encoding="utf-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    _s, memory, get = _way(kind, monkeypatch, "direct", tmp_path)
    get(f"{A}/page")
    assert memory.sent
    for r, proxies, verify in memory.sent:
        assert proxies.get("https") == "http://proxy.example:3128"
        assert verify == str(bundle)
        assert r.headers.get("Authorization") is None


def _update_helper():
    spec = importlib.util.spec_from_file_location("apply_update_row1534", ROOT / "scripts" / "apply_update.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_every_environment_for_a_program_the_app_starts_names_an_empty_login_file(saved, tmp_path, monkeypatch):
    from src.llm import vllm_lifecycle

    saved("default")
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    envs = [model_store.child_env(), model_store.child_env({"NETRC": "x"}), model_store.launch_env(),
            vllm_lifecycle._install_env(tmp_path), _update_helper().child_env()]
    assert [e["NETRC"] for e in envs] == [os.devnull] * len(envs)
    for env in envs:
        monkeypatch.setenv("NETRC", env["NETRC"])
        assert requests.utils.get_netrc_auth(f"{A}/page") is None


def test_pip_started_with_that_environment_sends_no_saved_login(saved, tmp_path):
    """The real pip against a stand-in on this machine: with the person's environment it sends the login, with the app's it does not."""
    pytest.importorskip("pip")
    saved("default")
    seen: list[str | None] = []

    class _Index(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Index)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def run(env: dict) -> list[str | None]:
        seen.clear()
        subprocess.run(
            [sys.executable, "-m", "pip", "--isolated", "download", "--no-deps", "--no-cache-dir", "--retries", "0", "--timeout", "10",
             "--disable-pip-version-check", "--index-url", f"http://127.0.0.1:{server.server_port}/simple",
             "-d", str(tmp_path / "out"), "nothing-here"],
            env={**env, "NO_PROXY": "*", "no_proxy": "*"}, capture_output=True, timeout=120, check=False)
        return list(seen)

    try:
        theirs, ours = run(dict(os.environ)), run(model_store.child_env())
    finally:
        server.shutdown()
        server.server_close()
    assert theirs and set(theirs) == {_basic("person", "NETRC-SECRET")}, "the control"
    assert ours and set(ours) == {None}


def test_no_session_of_the_app_is_a_plain_one():
    """Every request goes through ``NoSavedLoginSession``: no other session, and no one-off call, which makes a plain session itself."""
    bare = re.compile(r"\brequests\.(?:Session|session|get|post|put|patch|delete|head|options|request)\(|\brequests\.(?:api|sessions)\b"
                      r"|from requests(?:\.\w+)? import .*\b(?:Session|session|get|post|put|patch|delete|head|options|request)\b")
    allowed = {"src/ingest/__init__.py": ["class NoSavedLoginSession(requests.Session):"]}
    found: dict[str, list[str]] = {}
    for top in ("src", "scripts"):
        for path in sorted((ROOT / top).rglob("*.py")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith("#"):
                    continue
                if bare.search(line) or re.match(r"class \w+\(.*\brequests\.Session\b", line):
                    found.setdefault(path.relative_to(ROOT).as_posix(), []).append(line.strip())
    assert found == allowed


def test_the_installers_pip_is_given_an_empty_login_file():
    sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert sh.index("\nexport NETRC=/dev/null\n") < sh.index("-m pip install")
    bundle = (ROOT / "scripts" / "build_offline_bundle.sh").read_text(encoding="utf-8")
    assert bundle.index("\nexport NETRC=/dev/null") < bundle.index("-m pip download")
    kit = (ROOT / "scripts" / "analysis" / "run_stage_a.py").read_text(encoding="utf-8")
    assert '"NETRC": os.devnull' in kit[kit.index('"-m", "pip", "install"'):][:400]
    ps1 = (ROOT / "install.ps1").read_text(encoding="utf-8")
    first, last = ps1.index("'-m', 'pip', 'install'"), ps1.rindex("'-m', 'pip', 'install'")
    assert ps1.index("$savedNetrc = $env:NETRC") < ps1.index("$env:NETRC = 'nul'") < first
    assert last < ps1.index("$env:NETRC = $savedNetrc"), "the person's own window gets its setting back"
    assert ps1.count("$env:NETRC = $savedNetrc") == 2, "also when an install stops half way"
