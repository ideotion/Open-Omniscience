"""A proxy address that cannot be used is refused with a plain reason, at save and where it would be used.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import io
import json
import re
import socket
import time
from pathlib import Path

import pytest
import requests

from src.ingest.airplane import install_airplane_socket_guard
from src.monitoring import errorlog, secret_scrub
from src.safety import fetcher as safe_fetcher
from src.safety import proxy_address
from src.safety import settings as safety_settings
from tests.js_source_helper import function_source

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
    "http://proxy.example:8080:bob:%s": "bad_port",
    "http://bob:%s": "bad_port",
    "http://bob:%s@e\u0301.example:80": "unreadable",
    "http://proxy.example:8080@bob:%s": "bad_port",
    "socks5h://bob:12\\%s\\@192.0.2.1:9050": "unreadable",
    "http://x:y@%s/z@192.0.2.1:8118": "unreadable",
    "socks5h://bob:%s[q@192.0.2.1:9050": "unreadable",
    "socks5h://bob:%s\u2100q@192.0.2.1:9050": "unreadable",
    "http://bob:%s\u20ac@192.0.2.1:8118": "unreadable",
    "socks5h://socks5h://bob:%s@192.0.2.1:9050": "unreadable",
    "socks5h://bob:%s@192.0.2.1;9050": "unreadable",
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
    for secret in proxy_address.secrets_of(address):
        if len(secret.strip()) >= secret_scrub.MIN_SECRET_CHARS:
            assert secret not in secret_scrub.scrubbed(f"x {secret} y")


@pytest.mark.parametrize(
    ("proxy", "kept"),
    [("socks5h://bob:%s@192.0.2.1:9050", False), ("socks4a://bob:%s@192.0.2.1:9050", False), ("http://bob:%s@192.0.2.1:8118", True)],
)
@pytest.mark.parametrize("target", ["http://www.example.org/b", "https://www.example.org/b"])
def test_a_redirect_hop_carries_the_proxys_header_only_for_an_http_proxy(tmp_path, monkeypatch, proxy, kept, target):
    _stored(tmp_path, http_proxy=proxy % PASSWORD)
    sent = []

    class _Stub(requests.adapters.BaseAdapter):
        def send(self, request, **_kwargs):
            sent.append(request)
            answer = requests.Response()
            answer.status_code, answer.url, answer.request, answer.raw = 200, request.url, request, io.BytesIO(b"")
            if len(sent) == 1:
                answer.status_code, answer.headers["Location"] = 302, target
            return answer

        def close(self):
            pass

    session = safe_fetcher.guarded_session(user_agent="test-agent", isolation_token="t")
    session.mount("http://", _Stub())
    session.mount("https://", _Stub())
    assert session.get("http://example.org/a", timeout=2).status_code == 200
    assert [r.url for r in sent] == ["http://example.org/a", target]
    assert "Proxy-Authorization" not in sent[0].headers
    assert ("Proxy-Authorization" in sent[1].headers) is (kept and target.startswith("http:"))


def test_a_pool_entry_that_cannot_be_used_is_named_by_its_place(tmp_path):
    for address in ADDRESSES:
        with pytest.raises(ValueError, match="proxy pool entry 2") as refused:
            safe_fetcher.validate_socks_pool(["socks5h://192.0.2.9:9050", address])
        assert "192.0.2" not in str(refused.value)


def test_an_address_in_a_record_loses_its_name_and_password_and_nothing_else_changes(tmp_path):
    line = json.dumps({"level": "ERROR", "message": f"through http://bob:{PASSWORD}@192.0.2.1:8118 today"})
    others = [json.dumps({"level": "BOOT", "message": "started"}), "half a line", '["a",  "list"]', "[" * 5000]
    path = tmp_path / "errors.jsonl"
    path.write_bytes("\n".join([line, *others]).encode() + b"\n\xff\n")
    assert errorlog.tidy_records() == 1
    first, *rest = path.read_bytes().split(b"\n")
    assert json.loads(first)["message"] == f"through http://{secret_scrub.REDACTED}@192.0.2.1:8118 today"
    assert rest[: len(others) + 1] == [*(o.encode() for o in others), b"\xff"]
    assert errorlog.tidy_records() == 0


def test_the_labels_of_a_record_are_never_taken_for_a_password(tmp_path):
    _stored(tmp_path, http_proxy="socks5h://bob:2026@192.0.2.1:9050")
    entry = {"at": "2026-12-24T10:00:00+00:00", "level": "HTTP", "logger": "a.2026", "path_kind": "route", "path": "/api/2026", "message": "in 2026"}
    path = tmp_path / "errors.jsonl"
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    assert errorlog.tidy_records() == 1
    assert json.loads(path.read_text(encoding="utf-8").split("\n")[0]) == {**entry, "message": f"in {secret_scrub.REDACTED}"}


@pytest.mark.parametrize(
    "text",
    [
        "GET https://medium.com:443/@bob/post failed", "http://localhost:8000/x?u=a@b.org refused", "Failed to parse: https://medium.com/@user/feed",
        "Failed to parse: http://h.example:99999", "Failed to parse: http://[::1]:99999/a", "write to a@b.example",
    ],
)
def test_an_address_with_no_name_and_password_stays_as_it_is(text):
    assert secret_scrub.scrubbed(text) == text


def test_a_long_text_is_read_in_a_time_that_grows_with_its_length():
    for piece in ("://a:", "Failed to parse:", "http://h.org:80/x,", "@", "netloc 'a:"):
        text = "@ " + piece * (400_000 // len(piece))
        began = time.process_time()
        secret_scrub.scrubbed(text)
        assert time.process_time() - began < 5, piece


@pytest.mark.parametrize(("shape", "code"), MALFORMED.items())
def test_each_malformed_address_has_its_reason(shape, code):
    address = shape % PASSWORD
    assert proxy_address.problem(address) == code
    assert PASSWORD not in proxy_address.problem_text(address)
    assert any(PASSWORD in s for s in proxy_address.secrets_of(address))


@pytest.mark.parametrize(
    "address",
    ["", "socks5h://127.0.0.1:9050", "SOCKS5://proxy.example", "socks4a://h:1", "http://u:p%40ss@h:8118/", "https://[2001:db8::1]:443", "socks5h://u:a b@h:1", "http://b\u00fccher.example:8118", "socks5h://news_1.example.:9050", "http://[fe80::1%eth0]:8118/", "http://\u0909\u0926\u093e\u0939\u0930\u0923.\u092a\u0930\u0940\u0915\u094d\u0937\u093e:3128"],
)
def test_a_usable_address_passes(address):
    assert proxy_address.problem(address) is None


@pytest.mark.parametrize("address", ADDRESSES)
def test_saving_a_malformed_address_is_refused_with_the_plain_reason(address):
    with pytest.raises(safety_settings.SafetySettingsError) as refused:
        safety_settings.save_settings({"http_proxy": address})
    assert str(refused.value) in proxy_address.PROBLEMS.values()


def test_a_stored_address_that_cannot_be_used_can_be_left_as_the_page_posts_it(tmp_path):
    """The page sends the mode and the field together."""
    bad = ADDRESSES[0]
    _stored(tmp_path, http_proxy=bad)
    with pytest.raises(safety_settings.ProxyAddressError):
        safety_settings.save_settings({"fetch_mode": "protected", "http_proxy": bad})
    assert safety_settings.save_settings({"fetch_mode": "transparent", "http_proxy": bad}).fetch_mode == "transparent"
    with pytest.raises(safety_settings.ProxyAddressError):
        safety_settings.save_settings({"fetch_mode": "transparent", "http_proxy": ADDRESSES[1]})
    assert safety_settings.save_settings({"fetch_mode": "transparent", "http_proxy": ""}).http_proxy == ""
    _stored(tmp_path, fetch_mode="transparent", http_proxy=bad, http_proxies=["socks5h://192.0.2.9:9050"])
    assert safety_settings.save_settings({"fetch_mode": "protected", "http_proxy": bad}).is_protected
    with pytest.raises(safety_settings.ProxyAddressError):
        safety_settings.save_settings({"http_proxy": bad, "http_proxies": []})
    _stored(tmp_path)
    good = "socks5h://127.0.0.1:9050"
    assert safety_settings.save_settings({"fetch_mode": "protected", "http_proxy": good}).http_proxy == good


def test_a_fetcher_given_a_malformed_address_refuses_without_quoting_it():
    from src.ingest import EthicalFetcher

    for address in ADDRESSES:
        with pytest.raises(ValueError, match="proxy address") as refused:
            EthicalFetcher(proxy=address)
        assert PASSWORD not in str(refused.value)


def test_the_startup_tidies_the_log():
    import inspect

    from src.api import main

    body = inspect.getsource(main)
    assert body.index("        _install_errorlog()\n") < body.index("        _tidy_error_log()\n")


def test_a_short_password_is_not_held_so_other_records_stay_readable(tmp_path):
    _stored(tmp_path, http_proxy="socks9://bob:abc@192.0.2.1:1")
    safety_settings.load_settings()
    assert secret_scrub.scrubbed("the alphabet starts with abc") == "the alphabet starts with abc"


def test_the_settings_answer_carries_the_reason_for_what_protected_mode_would_use(tmp_path):
    from src.api import safety

    def shown() -> str | None:
        return safety._settings_payload(safety_settings.load_settings())["proxy_problem"]

    _stored(tmp_path, http_proxy=ADDRESSES[0])
    assert shown() == proxy_address.PROBLEMS["unknown_scheme"]
    _stored(tmp_path, http_proxy=ADDRESSES[0], http_proxies=["socks5h://192.0.2.9:9050"])
    assert shown() is None
    _stored(tmp_path, http_proxies=["socks5h://192.0.2.9:9050", "socks5h://192.0.2.9:99999"])
    assert shown() == proxy_address.PROBLEMS["bad_port"]


def test_the_refusal_is_answered_whole_even_when_the_password_is_one_of_its_words():
    from fastapi import HTTPException

    from src.api import safety

    with pytest.raises(HTTPException) as refused:
        safety.update_settings(safety.SettingsUpdate(http_proxy="http://bob:proxy@192.0.2.1:99999"))
    assert refused.value.detail == proxy_address.PROBLEMS["bad_port"]


def test_every_password_in_use_is_kept_out_of_records_and_the_system_variables_count(tmp_path, monkeypatch):
    monkeypatch.setenv("Https_Proxy", "http://bob:SystemSecret@192.0.2.1:8118")
    many = [f"PoolSecret{n:03}" for n in range(300)]
    _stored(tmp_path, http_proxies=[f"socks5h://bob:{s}@192.0.2.1:9050" for s in many])
    for _ in range(2):
        safety_settings.load_settings()
        out = secret_scrub.scrubbed(" ".join([*many, "SystemSecret"]))
        assert "Secret" not in out
    with pytest.raises(safety_settings.ProxyAddressError):
        safety_settings.save_settings({"http_proxy": "http://bob:TypedSecret@192.0.2.1:0"})
    with pytest.raises(safety_settings.SafetySettingsError):
        safety_settings.save_settings({"http_proxies": ["socks5h://bob:TypedPool@192.0.2.1:0"]})
    assert secret_scrub.scrubbed("x TypedSecret TypedPool y") == f"x {secret_scrub.REDACTED} {secret_scrub.REDACTED} y"


@pytest.mark.parametrize("address", ["socks5h:127.0.0.1:9050", "socks5h//127.0.0.1:9050", "http:localhost:8118", "socks5h://tor proxy:9050", "http://http://127.0.0.1:80"])
def test_a_typing_error_in_an_address_with_no_password_takes_no_word_out_of_the_records(address):
    assert proxy_address.problem(address)
    with pytest.raises(safety_settings.ProxyAddressError):
        safety_settings.save_settings({"http_proxy": address})
    text = "socks5h http proxy at 127.0.0.1 and localhost"
    assert secret_scrub.scrubbed(text) == text


def test_the_page_shows_the_reason_and_translates_the_refused_save():
    page = Path("src/static/index.html").read_text(encoding="utf-8")
    script = Path("src/static/app-backup.js").read_text(encoding="utf-8")
    assert page.index('id="http-proxy"') < page.index('id="proxy-problem"') < page.index('id="proxy-in-use"')
    assert '_proxyProblem = s.proxy_problem || "";' in script
    paint = function_source(script, "_paintProxyInUse")
    assert "bad.hidden = !_proxyProblem" in paint
    assert "t(_proxyProblem)" in paint
    save = function_source(script, "saveFetchMode")
    assert '_proxyProblem = (r && r.proxy_problem) || "";' in save
    assert "t(e && e.message ? e.message : String(e))" in save


def test_every_reason_is_in_twelve_languages():
    files = [p for p in Path("src/static/locales").glob("*.json") if re.fullmatch(r"[a-z]{2}\.json", p.name)]
    assert len(files) == 12
    for path in files:
        words = json.loads(path.read_text(encoding="utf-8"))
        for sentence in proxy_address.PROBLEMS.values():
            assert words[sentence].strip()
            if path.stem != "en":
                assert words[sentence] != sentence
