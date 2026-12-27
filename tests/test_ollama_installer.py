"""
Tests for the in-app Ollama binary installer (download + verify + run).

The verification core is exercised with INJECTED fetchers (no real network): the
honesty guarantees — verify against GitHub's attested SHA-256, refuse on mismatch
or a missing attestation, refuse under airplane mode, and never run a script
outside the verified staging area — are all proven here.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from src.llm import installer


@pytest.fixture(autouse=True)
def _runtime_dir(tmp_path, monkeypatch):
    """Stage installer scripts under a temp dir, not the real data dir."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    # Make sure the kill switch starts clear for each test.
    from src.ingest import clear_kill_switch

    clear_kill_switch()
    yield
    clear_kill_switch()


_SCRIPT = b"#!/bin/sh\necho 'official ollama installer'\n"
_SHA = hashlib.sha256(_SCRIPT).hexdigest()


def _release(digest: str | None = f"sha256:{_SHA}", *, with_asset: bool = True) -> dict:
    assets = []
    if with_asset:
        asset = {
            "name": "install.sh",
            "browser_download_url": "https://example.test/ollama/install.sh",
        }
        if digest is not None:
            asset["digest"] = digest
        assets.append(asset)
    # Some unrelated assets, to prove we pick the right one.
    assets.append({"name": "ollama-linux-amd64.tar.zst", "digest": "sha256:" + "0" * 64})
    return {"tag_name": "v9.9.9", "assets": assets}


def _getters(release: dict, body: bytes = _SCRIPT):
    return (lambda _url: release), (lambda _url: body)


def test_resolve_and_verify_accepts_matching_digest():
    get_json, get_bytes = _getters(_release())
    data, version, sha, url = installer.resolve_and_verify(get_json, get_bytes)
    assert data == _SCRIPT
    assert version == "v9.9.9"
    assert sha == _SHA
    assert url == "https://example.test/ollama/install.sh"


def test_resolve_and_verify_refuses_checksum_mismatch():
    # GitHub attests one hash; the bytes we download are different -> refuse.
    get_json, get_bytes = _getters(_release(), body=b"tampered!\n")
    with pytest.raises(installer.InstallerVerificationError):
        installer.resolve_and_verify(get_json, get_bytes)


def test_resolve_and_verify_refuses_missing_attestation():
    # A release that does not attest a sha256 must NOT be run on faith.
    get_json, get_bytes = _getters(_release(digest=None))
    with pytest.raises(installer.InstallerVerificationError):
        installer.resolve_and_verify(get_json, get_bytes)


def test_resolve_and_verify_refuses_when_asset_absent():
    get_json, get_bytes = _getters(_release(with_asset=False))
    with pytest.raises(installer.InstallerVerificationError):
        installer.resolve_and_verify(get_json, get_bytes)


def test_prepare_stages_a_verified_script(monkeypatch):
    monkeypatch.setattr(installer, "platform_support", lambda: {"os": "linux", "arch": "x86_64", "scripted": True, "download_url": "x"})
    get_json, get_bytes = _getters(_release())
    prepared = installer.prepare_installer(get_json, get_bytes)
    assert prepared.sha256 == _SHA
    p = installer.Path(prepared.path)
    assert p.is_file()
    assert p.read_bytes() == _SCRIPT
    assert p.parent == installer.runtime_dir().resolve()
    # The staged path round-trips through install_status().
    st = installer.install_status()
    assert st["staged"] and st["staged"]["path"] == prepared.path


def test_prepare_refuses_under_airplane_mode(monkeypatch):
    monkeypatch.setattr(installer, "platform_support", lambda: {"os": "linux", "arch": "x86_64", "scripted": True, "download_url": "x"})
    from src.ingest import activate_kill_switch

    activate_kill_switch()
    get_json, get_bytes = _getters(_release())
    with pytest.raises(installer.InstallerUnavailable):
        installer.prepare_installer(get_json, get_bytes)


def test_prepare_refuses_unsupported_platform(monkeypatch):
    monkeypatch.setattr(
        installer,
        "platform_support",
        lambda: {"os": "macos", "arch": "arm64", "scripted": False, "download_url": "https://ollama.com/download/mac", "reason": "macOS ships a graphical installer."},
    )
    get_json, get_bytes = _getters(_release())
    with pytest.raises(installer.InstallerUnavailable):
        installer.prepare_installer(get_json, get_bytes)


def test_run_refuses_a_script_outside_the_staging_area(tmp_path):
    rogue = tmp_path / "rogue.sh"
    rogue.write_text("#!/bin/sh\necho pwned\n", encoding="utf-8")
    with pytest.raises(installer.InstallerError):
        list(installer.run_installer(str(rogue)))


def test_run_refuses_a_wrongly_named_file_in_the_staging_area():
    d = installer.runtime_dir()
    d.mkdir(parents=True, exist_ok=True)
    bad = d / "not-an-installer.sh"
    bad.write_text("#!/bin/sh\necho nope\n", encoding="utf-8")
    with pytest.raises(installer.InstallerError):
        list(installer.run_installer(str(bad)))


def test_run_refuses_when_no_unattended_elevation(monkeypatch):
    # Stage a real verified script, then deny elevation -> a clear error naming
    # the manual command, never a hang.
    monkeypatch.setattr(installer, "platform_support", lambda: {"os": "linux", "arch": "x86_64", "scripted": True, "download_url": "x"})
    get_json, get_bytes = _getters(_release())
    prepared = installer.prepare_installer(get_json, get_bytes)
    monkeypatch.setattr(installer, "_is_root", lambda: False)
    monkeypatch.setattr(installer, "can_run_unattended", lambda: False)
    with pytest.raises(installer.InstallerError) as ei:
        list(installer.run_installer(prepared.path))
    assert "terminal" in str(ei.value).lower()


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support); its reader selects on a pipe, which Windows refuses")
def test_run_executes_as_root_and_reports_exit(monkeypatch):
    # As "root" we run the staged script directly (sh <path>); a trivially-true
    # script exits 0 and the generator reports it.
    monkeypatch.setattr(installer, "platform_support", lambda: {"os": "linux", "arch": "x86_64", "scripted": True, "download_url": "x"})
    body = b"#!/bin/sh\necho hello-from-installer\nexit 0\n"
    get_json, get_bytes = _getters(_release(digest="sha256:" + hashlib.sha256(body).hexdigest()), body=body)
    prepared = installer.prepare_installer(get_json, get_bytes)
    monkeypatch.setattr(installer, "_is_root", lambda: True)
    out = list(installer.run_installer(prepared.path))
    assert any("hello-from-installer" in line for line in out)
    assert out[-1] == "__exit__ 0"


def test_platform_support_linux_is_scripted():
    # The real host running the suite is Linux (CI) — sanity-check the contract.
    import platform as _p

    if _p.system().lower() == "linux":
        assert installer.platform_support()["scripted"] is True


def test_windows_is_offered_no_scripted_install(monkeypatch):
    """THE GUARD FOR THE WIN32 SKIPS. Three tests that run the scripted install skip on Windows, whose pipes cannot be
    selected on, because ``platform_support`` never offers that install there. If Windows is ever offered it, this fails,
    and those skips (``grep -rn "installer.platform_support" tests``) must be revisited before the path ships."""
    import platform as _p

    monkeypatch.setattr(_p, "system", lambda: "Windows")
    assert installer.platform_support()["scripted"] is False
    for path in ("tests/test_ollama_installer.py", "tests/test_child_env_passphrase.py",
                 "tests/test_ai_install_protected_switch.py"):
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
        assert "installer.platform_support" in text, f"{path}: a win32 skip that does not cite its reason"


# --- what a fresh system lacks, and a script that fails late (field case 2026-12-27) ------------------------------------------------------

_NEEDS_ZSTD = b"#!/bin/sh\n# needs zstd\necho ran\n"


def _prepared(monkeypatch, body: bytes):
    monkeypatch.setattr(installer, "platform_support", lambda: {"os": "linux", "arch": "x86_64", "scripted": True, "download_url": "x"})
    monkeypatch.setattr(installer, "_is_root", lambda: True)
    get_json, get_bytes = _getters(_release(digest="sha256:" + hashlib.sha256(body).hexdigest()), body=body)
    return installer.prepare_installer(get_json, get_bytes)


def _has(monkeypatch, *programs):
    monkeypatch.setattr(installer.shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}" if name in programs else None)


def test_a_program_the_script_needs_is_named_with_the_command_that_installs_it(monkeypatch):
    p = _prepared(monkeypatch, _NEEDS_ZSTD)
    _has(monkeypatch, "apt-get", "curl", "tar")
    assert p.to_dict()["missing_tools"] == ["zstd"]
    assert p.to_dict()["missing_tools_command"] == "apt-get update; apt-get install zstd"
    assert installer.install_status()["staged"]["missing_tools"] == ["zstd"]
    monkeypatch.setattr(installer, "_is_root", lambda: False)
    assert installer.missing_tools_fields(p.path)["missing_tools_command"] == "sudo apt-get update; sudo apt-get install zstd"
    _has(monkeypatch, "curl")
    assert installer.missing_tools_fields(p.path) == {"missing_tools": ["zstd"], "missing_tools_command": None}
    _has(monkeypatch, "zstd")
    assert installer.missing_tools_fields(p.path) == {"missing_tools": [], "missing_tools_command": None}


def test_the_command_for_a_missing_program_has_no_pipe(monkeypatch):
    # The person this was written for has no "|" key within reach.
    for _name, cmd in installer._PACKAGE_MANAGERS:
        assert "|" not in cmd


def test_a_script_that_would_refuse_is_not_started(monkeypatch):
    p = _prepared(monkeypatch, _NEEDS_ZSTD)
    _has(monkeypatch, "apt-get")
    monkeypatch.setattr(installer.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(installer.InstallerUnavailable) as ei:
        list(installer.run_installer(p.path))
    assert str(ei.value) == installer.MISSING_TOOLS_REFUSAL


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
@pytest.mark.parametrize("body, interrupted", [
    (b"echo '>>> Downloading ollama-linux-amd64.tar.zst'\nexit 1\n", True),
    (b"echo '>>> Downloading ollama-linux-amd64.tar.zst'\necho '>>> Creating ollama user...'\nexit 1\n", False),
    (b"echo 'This version requires something'\nexit 1\n", False),
])
def test_a_failed_run_is_half_unpacked_only_when_it_stopped_there(monkeypatch, body, interrupted):
    from src.llm import install_transport as it

    marks: list = []
    monkeypatch.setattr(it, "mark_ollama_install_interrupted", lambda reason=None: marks.append(reason))
    monkeypatch.setattr(it, "clear_ollama_install_interrupted", lambda: marks.append("cleared"))
    p = _prepared(monkeypatch, b"#!/bin/sh\n" + body)
    out = list(installer.run_installer(p.path))
    assert out[-1] == "__exit__ 1"
    assert marks == (["failed"] if interrupted else ["cleared"] if b"Creating" in body else []), marks


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
@pytest.mark.parametrize("unpacked, marked", [(False, ["failed", "failed"]), (True, [])])
def test_a_page_closed_in_the_middle_leaves_the_mark(monkeypatch, unpacked, marked):
    from src.llm import install_transport as it

    marks: list = []
    monkeypatch.setattr(it, "mark_ollama_install_interrupted", lambda reason=None: marks.append(reason))
    body = b"#!/bin/sh\necho '>>> Downloading ollama-linux-amd64.tar.zst'\n"
    body += b"echo '>>> Creating ollama user...'\n" if unpacked else b""
    p = _prepared(monkeypatch, body + b"while echo part; do sleep 0.05; done\nexit 1\n")
    run = installer.run_installer(p.path)
    for line in run:
        if line == "part":
            break
    run.close()
    assert marks == marked


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
def test_a_run_that_finishes_after_its_page_closed_is_an_install(monkeypatch):
    from src.llm import install_transport as it

    marks: list = []
    monkeypatch.setattr(it, "mark_ollama_install_interrupted", lambda reason=None: marks.append(reason))
    monkeypatch.setattr(it, "clear_ollama_install_interrupted", lambda: marks.append("cleared"))
    p = _prepared(monkeypatch, b"#!/bin/sh\necho '>>> Downloading ollama-linux-amd64.tar.zst'\nsleep 0.3\nexit 0\n")
    run = installer.run_installer(p.path)
    next(run)
    run.close()
    assert marks == ["failed", "cleared"]


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
def test_a_second_run_waits_for_the_first(monkeypatch):
    p = _prepared(monkeypatch, b"#!/bin/sh\necho one\nsleep 0.2\nexit 0\n")
    first = installer.run_installer(p.path)
    assert next(first) == "one"
    with pytest.raises(installer.InstallerUnavailable) as ei:
        list(installer.run_installer(p.path))
    assert str(ei.value) == installer.ALREADY_RUNNING_REFUSAL
    first.close()
    assert list(installer.run_installer(p.path))[-1] == "__exit__ 0"


@pytest.mark.parametrize("stalled", [False, True])
def test_a_closed_page_ends_the_run_at_once_and_off_the_servers_own_thread(monkeypatch, stalled):
    """The run's close waits for its script, which can take as long as the download: on the server's own thread it held up every request."""
    import asyncio
    import threading
    import time

    from src.api import llm

    closed: list = []
    release = threading.Event()

    def run(_path):
        try:
            while True:
                time.sleep(0.01)
                yield "part"
        finally:
            closed.append(threading.current_thread() is loop_thread)
            release.wait(20)
            closed.append("ended")

    monkeypatch.setattr(installer, "run_installer", run)
    monkeypatch.setattr(llm, "_refuse_protected_ai_install", lambda: None)
    loop_thread = threading.current_thread()

    async def drive() -> float:
        sent = 0

        async def receive():
            while sent < 3:
                await asyncio.sleep(0.01)
            return {"type": "http.disconnect"}

        async def send(_message):
            nonlocal sent
            sent += 1
            if stalled and sent >= 3:
                await asyncio.sleep(60)  # a page that reads no more and then goes

        response = llm.llm_install_run(llm.InstallRunRequest(path="x"))
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 10)
        for _ in range(200):
            if closed:
                break
            await asyncio.sleep(0.01)
        before = time.monotonic()
        await asyncio.sleep(0.01)
        return time.monotonic() - before

    try:
        pause = asyncio.run(drive())
        assert closed == [False], closed  # closed, by another thread, and still waiting while the server answers
        assert pause < 5
    finally:
        release.set()


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
@pytest.mark.parametrize("unpacked, want", [(False, ["offline"]), (True, ["cleared"])])
def test_a_stop_after_the_unpacking_leaves_ollama_installed(monkeypatch, unpacked, want):
    from src.llm import install_transport as it

    marks: list = []
    monkeypatch.setattr(it, "mark_ollama_install_interrupted", lambda reason=None: marks.append(reason))
    monkeypatch.setattr(it, "clear_ollama_install_interrupted", lambda: marks.append("cleared"))
    stop: list = []
    monkeypatch.setattr(it, "install_watch", lambda: type("W", (), {"stop_reason": lambda self: stop[0] if stop else None})())
    body = b"#!/bin/sh\necho '>>> Downloading ollama-linux-amd64.tar.zst'\n"
    body += b"echo '>>> Installing CUDA driver...'\n" if unpacked else b""
    p = _prepared(monkeypatch, body + b"echo waiting\nsleep 20\n")
    with pytest.raises(installer.InstallerUnavailable) as ei:
        for line in installer.run_installer(p.path):
            if line == "waiting":
                stop.append("offline")
    assert marks == want
    assert (str(ei.value) == installer.STOPPED_LATER) is isinstance(ei.value, installer.InstallerStoppedLater) is unpacked


@pytest.mark.parametrize("raised, installed", [
    (installer.InstallerUnavailable(installer.ALREADY_RUNNING_REFUSAL), False),
    (installer.InstallerStoppedLater(installer.STOPPED_LATER), True),
])
def test_only_a_run_that_unpacked_ollama_says_it_is_installed(monkeypatch, raised, installed):
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api import llm

    def run(_path):
        raise raised
        yield

    monkeypatch.setattr(installer, "run_installer", run)
    monkeypatch.setattr(installer, "ollama_present", lambda: True)  # half unpacked by the run still going
    monkeypatch.setattr(llm, "_refuse_protected_ai_install", lambda: None)
    app = FastAPI()
    app.include_router(llm.router)
    r = TestClient(app).post("/api/llm/install/run", json={"path": "x"})
    assert json.loads(r.text) == {"event": "error", "error": str(raised), "installed": installed}


def test_the_newest_prepared_script_is_the_one_shown(monkeypatch):
    import os

    old, new = _prepared(monkeypatch, b"#!/bin/sh\necho one\n"), _prepared(monkeypatch, b"#!/bin/sh\necho two\n")
    for newest, other in ((old, new), (new, old)):
        os.utime(other.path, (1, 1))
        os.utime(newest.path, (9, 9))
        assert installer.install_status()["staged"]["path"] == newest.path


def test_the_end_of_a_run_says_whether_ollama_is_there(monkeypatch):
    import asyncio
    import json

    from src.api import llm as api

    monkeypatch.setattr(api, "_refuse_protected_ai_install", lambda: None)
    monkeypatch.setattr(installer, "run_installer", lambda path: iter(["ERROR: driver", "__exit__ 1"]))
    monkeypatch.setattr(installer, "ollama_present", lambda: True)

    async def read():
        return [c async for c in api.llm_install_run(api.InstallRunRequest(path="x")).body_iterator]

    said = "".join(c if isinstance(c, str) else c.decode() for c in asyncio.run(read()))
    assert json.loads(said.strip().splitlines()[-1]) == {"event": "done", "exit_code": 1, "ollama_present": True}


@pytest.mark.skipif(sys.platform == "win32", reason="the scripted Ollama install runs on Linux only (installer.platform_support)")
def test_the_scripts_colour_codes_are_left_out(monkeypatch):
    p = _prepared(monkeypatch, b"#!/bin/sh\nprintf '\\033[1m\\033[31mERROR:\\033(B\\033[m no\\n'\n")
    assert list(installer.run_installer(p.path))[0] == "ERROR: no"


def test_the_command_survives_a_space_in_the_folder(monkeypatch):
    monkeypatch.setattr(installer, "_is_root", lambda: False)
    assert installer.manual_command("/home/a b/i.sh") == "sudo sh '/home/a b/i.sh'"


# --- the background service Ollama's own installer sets up ----------------------------------------------------------------------------------

@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads Linux's process list and systemd's links")
def test_a_background_service_is_recognised_without_running_anything(tmp_path, monkeypatch):
    import os

    from src.llm import ollama_lifecycle as ol
    from tests.os_scope import scope_os

    proc, units = tmp_path / "proc", tmp_path / "units"
    (proc / "41").mkdir(parents=True)
    (proc / "41" / "comm").write_text("ollama\n", encoding="utf-8")
    (units / "default.target.wants").mkdir(parents=True)
    monkeypatch.setattr(ol, "_PROC", proc)
    monkeypatch.setattr(ol, "_UNITS", units)
    monkeypatch.setattr(ol.subprocess, "Popen", lambda *a, **k: pytest.fail("ran a command"))
    me = os.getuid()
    assert ol.system_service() is None, "the person's own Ollama is not a service"
    scope_os(monkeypatch, ol, getuid=lambda: me + 1)
    found = ol.system_service()
    assert found["user"] and found["at_boot"] is False and found["stop_command"] is None
    (units / "default.target.wants" / "ollama.service").symlink_to("/etc/systemd/system/ollama.service")  # as systemd writes it
    scope_os(monkeypatch, ol, getuid=lambda: me)
    assert ol.system_service() == {"user": None, "at_boot": True, "stop_command": "sudo systemctl disable --now ollama"}


def test_the_storage_report_carries_the_service(monkeypatch):
    from src.llm import model_store, ollama_lifecycle

    svc = {"user": "ollama", "at_boot": True, "stop_command": "x"}
    monkeypatch.setattr(ollama_lifecycle, "system_service", lambda: svc)
    assert model_store.store_report()["ollama"]["service"] == svc
