"""A proxy address that cannot be used is refused with a plain reason, at save and where it would be used.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import re
import socket
from pathlib import Path

import pytest

from src.ingest.airplane import install_airplane_socket_guard
from src.monitoring import errorlog, secret_scrub
from src.safety import fetcher as safe_fetcher
from src.safety import proxy_address
from src.safety import settings as safety_settings

PASSWORD = "Pw7qXkZt2"
#: One shape for each way an address can be unusable.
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


@pytest.mark.parametrize("address", ADDRESSES)
def test_a_stored_address_that_cannot_be_used_is_refused_in_the_apps_own_words(tmp_path, address):
    _stored(tmp_path, http_proxy=address)
    for go in (safe_fetcher.make_fetcher, lambda: safe_fetcher.guarded_session(user_agent="test-agent").get("https://example.org/", timeout=2)):
        with pytest.raises(safe_fetcher.TransportUnavailable) as refused:
            go()
        assert str(refused.value) == f"{safe_fetcher.BAD_PROXY_REFUSAL} {proxy_address.problem_text(address)}"
    settings = safety_settings.load_settings()
    assert safe_fetcher.transport_summary(settings) == {"kind": "refused", "reason": "bad-address"}
    assert secret_scrub.scrubbed(f"x {PASSWORD} y") == f"x {secret_scrub.REDACTED} y"


def test_a_pool_entry_that_cannot_be_used_is_named_by_its_place(tmp_path):
    for address in ADDRESSES:
        with pytest.raises(ValueError, match="proxy pool entry 2") as refused:
            safe_fetcher.validate_socks_pool(["socks5h://192.0.2.9:9050", address])
        assert "192.0.2" not in str(refused.value)


def test_an_address_in_a_kept_record_loses_its_name_and_password(tmp_path):
    line = json.dumps({"level": "ERROR", "message": f"through http://bob:{PASSWORD}@192.0.2.1:8118 today"})
    other = json.dumps({"level": "BOOT", "message": "started"})
    path = tmp_path / "errors.jsonl"
    path.write_text(f"{other}\n{line}\n", encoding="utf-8")
    assert errorlog.clear_proxy_passwords() == 1
    first, second, _end = path.read_text(encoding="utf-8").split("\n")
    assert first == other
    assert json.loads(second)["message"] == "through http://***@192.0.2.1:8118 today"
    assert errorlog.clear_proxy_passwords() == 0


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


def test_a_fetcher_given_a_malformed_address_refuses_without_quoting_it():
    from src.ingest import EthicalFetcher

    for address in ADDRESSES:
        with pytest.raises(ValueError, match="proxy address") as refused:
            EthicalFetcher(proxy=address)
        assert PASSWORD not in str(refused.value)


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
