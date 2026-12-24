"""A proxy address that cannot be used is refused with a plain reason, and its password reaches no output.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import io
import json
import logging
import re
import socket
import zipfile
from pathlib import Path

import pytest

from src.ingest.airplane import install_airplane_socket_guard
from src.monitoring import errorlog, secret_scrub
from src.safety import fetcher as safe_fetcher
from src.safety import proxy_address
from src.safety import settings as safety_settings

PASSWORD = "Pw7qXkZt2"
#: Malformed in every way the network libraries were seen to quote an address, and in some they were not.
MALFORMED = {
    "socks9://bob:%s@192.0.2.1:9050": "unknown_scheme",
    "foo://bob:%s@192.0.2.1:9050": "unknown_scheme",
    "bob:%s@192.0.2.1:9050": "no_scheme",
    "://bob:%s@192.0.2.1:9050": "no_scheme",
    "http://bob:%s@192.0.2.1:99999": "bad_port",
    "socks5h://bob:%s@192.0.2.1:99999": "bad_port",
    "socks5h://bob:%s@192.0.2.1:abc": "bad_port",
    "http://bob:%s@192.0.2.1:0": "bad_port",
    "http://bob:12/%s@192.0.2.1:8118": "unreadable",
    "http://bob:%s#x@192.0.2.1:8118": "unreadable",
    "socks5h://bob:%s?x@192.0.2.1:9050": "unreadable",
    "socks5h://bob:%s@": "unreadable",
    "http://bob:%s@[::1:8118": "unreadable",
    "http://bob:%s\n@192.0.2.1:8118": "unreadable",
}
ADDRESSES = [shape % PASSWORD for shape in MALFORMED]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Its own settings file and log, no lookup and no connection, and nothing held from another test."""

    def _refuse(*_a, **_k):
        raise OSError("no network in this test")

    install_airplane_socket_guard()  # before the swap, or it would keep the swapped call as the real one
    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(safety_settings, "_use_kv", lambda: False)
    monkeypatch.setattr(safety_settings, "_path", lambda: tmp_path / "safety.json")
    monkeypatch.setattr(errorlog, "_log_path", lambda: tmp_path / "errors.jsonl")
    monkeypatch.setattr(secret_scrub, "_PROXY_HELD", (), raising=False)
    for name in ("OO_FETCH_MODE", "OO_HTTP_PROXY", "OO_HTTP_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    secret_scrub.forget_held()
    yield
    secret_scrub.forget_held()


def _stored(tmp_path: Path, **values) -> None:
    (tmp_path / "safety.json").write_text(json.dumps({"fetch_mode": "protected", **values}), encoding="utf-8")


@pytest.mark.parametrize(("shape", "code"), MALFORMED.items())
def test_each_malformed_address_has_its_reason(shape, code):
    address = shape % PASSWORD
    assert proxy_address.problem(address) == code
    assert PASSWORD not in proxy_address.problem_text(address)
    assert any(PASSWORD in s for s in proxy_address.secrets_of(address))


@pytest.mark.parametrize(
    "address",
    ["", "socks5h://127.0.0.1:9050", "SOCKS5://proxy.example", "socks4a://h:1", "http://u:p%40ss@h:8118/", "https://[2001:db8::1]:443", "socks5h://u:a b@h:1"],
)
def test_a_usable_address_passes(address):
    assert proxy_address.problem(address) is None


@pytest.mark.parametrize("address", ADDRESSES)
def test_saving_a_malformed_address_is_refused_with_the_plain_reason(address):
    with pytest.raises(safety_settings.SafetySettingsError) as refused:
        safety_settings.save_settings({"http_proxy": address})
    assert str(refused.value) in proxy_address.PROBLEMS.values()


def test_transparent_mode_and_an_emptied_address_can_still_be_saved_over_a_malformed_one(tmp_path):
    _stored(tmp_path, http_proxy=ADDRESSES[0])
    assert safety_settings.save_settings({"fetch_mode": "transparent"}).fetch_mode == "transparent"
    assert safety_settings.save_settings({"http_proxy": ""}).http_proxy == ""


@pytest.mark.parametrize("address", ADDRESSES)
@pytest.mark.parametrize("kind", ["one", "pool"])
def test_a_stored_malformed_address_is_refused_and_its_password_is_in_no_output(tmp_path, caplog, address, kind):
    from fastapi.testclient import TestClient

    from src.api.main import app

    _stored(tmp_path, **({"http_proxy": address} if kind == "one" else {"http_proxies": ["socks5h://192.0.2.9:9050", address]}))
    settings = safety_settings.load_settings()
    said: list[str] = []
    logger = logging.getLogger("tests.proxy_address")
    handler = errorlog._JsonlErrorHandler(level=logging.WARNING)
    logger.addHandler(handler)
    try:
        said.append(json.dumps(safe_fetcher.transport_summary(settings)))
        said.append(json.dumps(safe_fetcher.proxies_in_use(settings)))
        for go in (
            lambda: safe_fetcher.guarded_session(user_agent="test-agent").get("https://example.org/", timeout=2),
            lambda: safe_fetcher.make_fetcher().fetch("https://example.org/"),
        ):
            try:
                go()
            except safe_fetcher.TransportUnavailable as exc:
                said.append(str(exc))
                logger.exception("fetch failed: %s", exc)
            else:
                pytest.fail("a request went out with an address that cannot be used")
        # an older version's line, written before the password was known to be one
        logger.error("Unable to determine SOCKS version from %s", address)
    finally:
        logger.removeHandler(handler)
    recorded = errorlog.recent_errors()
    assert len(recorded) >= 3, "the failures were not recorded, so nothing was checked"
    said.append(json.dumps(recorded))
    said.append(json.dumps(errorlog.summary(), default=str))
    client = TestClient(app)
    bundle = client.post("/api/diagnostics/debug-bundle")
    assert bundle.status_code == 200
    raw = bundle.content
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            raw = b"\n".join(z.read(n) for n in z.namelist())
    said.append(raw.decode("utf-8", "replace"))
    for text in said:
        assert PASSWORD not in text


def test_a_fetcher_given_a_malformed_address_refuses_without_quoting_it():
    from src.ingest import EthicalFetcher

    for address in ADDRESSES:
        with pytest.raises(ValueError, match="proxy address") as refused:
            EthicalFetcher(proxy=address)
        assert PASSWORD not in str(refused.value)


@pytest.mark.parametrize(
    "sentence", ["Unable to determine SOCKS version from %s", "x (Failed to parse: %s)", "proxy pool entry is not a SOCKS proxy (refused, no downgrade): '%s'"]
)
def test_a_line_from_before_the_address_was_replaced_loses_its_password_with_nothing_held(sentence):
    for address in ADDRESSES:
        if "\n" not in address:
            out = secret_scrub.scrubbed(sentence % address)
            assert PASSWORD not in out
            assert "bob" not in out
    line = json.dumps({"msg": sentence % ADDRESSES[0], "mail": "a@b.example"})
    assert json.loads(secret_scrub.scrubbed(line))["mail"] == "a@b.example"


def test_the_log_already_on_disk_loses_the_password_and_every_other_line_keeps_its_bytes(tmp_path, caplog):
    kept = ['{"at": "2026-01-01T00:00:00+00:00",  "level": "BOOT", "message": "caf\u00e9"}', "not a record", '["a", "list"]', ""]
    quoted = f"Unable to determine SOCKS version from {ADDRESSES[0]}"
    unreachable = f"{quoted}\nafter it"
    held = json.dumps({"level": "ERROR", "message": f"the word {PASSWORD} alone"})
    old = json.dumps({"level": "ERROR", "logger": "x", "message": quoted, "traceback_tail": unreachable})
    path = tmp_path / "errors.jsonl"
    path.write_bytes("\n".join([kept[0], old, kept[1], held, f"half a line {quoted}", *kept[2:]]).encode() + b"\xff\n")
    _stored(tmp_path, http_proxy=ADDRESSES[0])
    with caplog.at_level(logging.WARNING):
        assert errorlog.clear_proxy_passwords() == 3
    after = path.read_bytes()
    assert PASSWORD.encode() not in after
    lines = after.split(b"\n")
    assert [lines[0], lines[2], lines[5]] == [k.encode() for k in kept[:3]]
    assert lines[6] == b"\xff"
    assert json.loads(lines[1])["traceback_tail"].endswith("after it")
    assert "removed from 3 record(s)" in caplog.text
    assert PASSWORD not in caplog.text
    assert errorlog.clear_proxy_passwords() == 0
    assert path.read_bytes() == after


def test_a_log_that_cannot_be_rewritten_is_left_whole_and_tried_again(tmp_path, monkeypatch, caplog):
    path = tmp_path / "errors.jsonl"
    line = json.dumps({"level": "ERROR", "message": f"Failed to parse: {ADDRESSES[4]}"}) + "\n"
    path.write_text(line, encoding="utf-8")

    def _held(*_a, **_k):
        raise PermissionError(f"{path} {PASSWORD}")

    with monkeypatch.context() as m, caplog.at_level(logging.WARNING):
        m.setattr(errorlog, "atomic_replace", _held)
        assert errorlog.clear_proxy_passwords() is None
    assert path.read_text(encoding="utf-8") == line
    assert PASSWORD not in caplog.text
    assert errorlog.clear_proxy_passwords() == 1


def test_the_startup_clears_the_log():
    import inspect

    from src.api import main

    body = inspect.getsource(main)
    assert body.index("        _install_errorlog()\n") < body.index("        _clear_proxy_passwords()\n")


def test_a_short_password_is_not_held_so_other_records_stay_readable(tmp_path):
    _stored(tmp_path, http_proxy="socks9://bob:abc@192.0.2.1:1")
    safety_settings.load_settings()
    assert secret_scrub.scrubbed("the alphabet starts with abc") == "the alphabet starts with abc"


def test_the_settings_answer_carries_the_reason(tmp_path):
    from src.api import safety

    _stored(tmp_path, http_proxy=ADDRESSES[0])
    assert safety._settings_payload(safety_settings.load_settings())["proxy_problem"] == proxy_address.PROBLEMS["unknown_scheme"]


def test_every_reason_is_in_twelve_languages():
    files = [p for p in Path("src/static/locales").glob("*.json") if re.fullmatch(r"[a-z]{2}\.json", p.name)]
    assert len(files) == 12
    for path in files:
        words = json.loads(path.read_text(encoding="utf-8"))
        for sentence in proxy_address.PROBLEMS.values():
            assert words[sentence].strip()
            if path.stem != "en":
                assert words[sentence] != sentence
