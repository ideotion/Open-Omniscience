"""The patents precondition script (row 1001; 0.7 gate row A; S07-01 S0): what it asks, what it refuses, how it decides.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

No network: a fake session serves invented answers. Mostly negative space -- nothing is sent without ``--online``, a redirect off
the listed hosts is named and not followed, a sign-in link on a web page is not a gate, a gate is never read as a pass, a file
only counts by its first bytes, and the artifact fits what a person can send back.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("uspto_precondition_check", ROOT / "scripts" / "uspto_precondition_check.py")
assert _spec is not None and _spec.loader is not None
U = importlib.util.module_from_spec(_spec)
sys.modules["uspto_precondition_check"] = U
_spec.loader.exec_module(U)

ZIP_HEAD = b"PK\x03\x04" + b"\x00" * 60
FILE = "https://bulkdata.uspto.gov/data/patent/assignment/ad20261209.zip"


class _Resp:
    def __init__(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def iter_content(self, n: int):
        for i in range(0, len(self._body), n):
            yield self._body[i : i + n]

    def close(self) -> None:
        pass


class _Session:
    def __init__(self, answers: dict[str, _Resp]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, dict]] = []

    def get(self, url: str, headers=None, **_kw):
        self.asked.append((url, dict(headers or {})))
        return self.answers.get(url, _Resp(404, b"<html>not found</html>"))


def _html(body: str) -> bytes:
    return f"<!DOCTYPE html><html><body>{body}</body></html>".encode()


CPC_HOME = _html('<a href="/about">About</a> <a href="/legal/terms-of-use">Terms of use</a> <a href="https://elsewhere.test/licence">x</a>')
CPC_TERMS = _html("<p>The CPC scheme may be reused freely. Copyright 2026 the offices. Nothing else here.</p>")


def _site(**over: _Resp) -> _Session:
    answers = {
        U.PROBES["odp_dataset_page"]: _Resp(200, _html('<a href="/signin">Sign in</a> Patent assignment daily')),
        U.PROBES["odp_product_api"]: _Resp(403, b'{"message": "Missing API key: X-API-KEY"}'),
        U.PROBES["legacy_directory"]: _Resp(200, _html('<a href="ad20261208.zip">a</a> <a href="ad20261209.zip">b</a>')),
        FILE: _Resp(206, ZIP_HEAD),
        U.PROBES["cpc_home"]: _Resp(200, CPC_HOME),
        "https://www.cooperativepatentclassification.org/legal/terms-of-use": _Resp(200, CPC_TERMS),
    }
    answers.update({k.replace("__", "/"): v for k, v in over.items()})
    return _Session(answers)


def _now() -> datetime:
    return datetime(2026, 12, 10, tzinfo=UTC)


def test_a_daily_file_that_comes_back_without_a_key_reads_keyless_and_only_its_first_bytes_are_asked():
    s = _site()
    report = U.run(s, now=_now)
    assert report["verdicts"]["padx"] == "keyless"
    (file_ask,) = [h for u, h in s.asked if u == FILE]
    assert file_ask == {"Range": f"bytes=0-{U.FILE_HEAD_BYTES - 1}"}
    assert report["records"]["daily_file"]["first_bytes"] == "zip"
    assert not any("api_key" in u.lower() or "x-api-key" in json.dumps(h).lower() for u, h in s.asked), "a key was sent"


def test_a_key_demand_with_no_other_route_reads_gated_never_keyless():
    s = _site(**{U.PROBES["legacy_directory"]: _Resp(410, b"gone")})
    report = U.run(s, now=_now)
    assert report["verdicts"]["padx"] == "gated"
    assert "daily_file" not in report["records"]


def test_a_sign_in_page_served_in_place_of_the_file_is_gated_not_keyless():
    s = _site(**{FILE: _Resp(200, _html("Please sign in with ID.me"))})
    report = U.run(s, now=_now)
    assert report["verdicts"]["padx"] != "keyless"
    assert report["records"]["daily_file"]["first_bytes"] == "html"


def test_a_redirect_off_the_listed_hosts_is_named_and_not_followed():
    s = _site(**{FILE: _Resp(302, headers={"Location": "https://api.id.me/oauth/authorize?client=x"})})
    report = U.run(s, now=_now)
    rec = report["records"]["daily_file"]
    assert rec["left_for_host"] == "api.id.me"
    assert not any("id.me" in u for u, _h in s.asked), "the sign-in host was asked"
    assert report["verdicts"]["padx"] == "gated"


def test_a_sign_in_link_on_a_web_page_is_listed_never_counted_as_a_gate():
    report = U.run(_site(), now=_now)
    page = report["records"]["odp_dataset_page"]
    assert page["asks_for_key"] is False and "sign in" in page["key_words_seen"]


def test_nothing_answering_is_inconclusive_never_a_pass_or_a_decline():
    s = _Session({})
    report = U.run(s, now=_now)
    assert report["verdicts"]["padx"] == "inconclusive"
    assert report["verdicts"]["cpc_terms"] == "not fetched"


def test_the_cpc_terms_are_fetched_for_a_person_and_only_on_the_same_site():
    s = _site()
    report = U.run(s, now=_now)
    assert report["verdicts"]["cpc_terms"] == "fetched, a person reads it"
    (page,) = report["cpc_terms_pages"]
    assert page["sha256"] and any("reused freely" in e for e in page["excerpts"])
    assert not any("elsewhere.test" in u for u, _h in s.asked)


def test_every_address_asked_is_on_the_listed_hosts():
    s = _site()
    U.run(s, now=_now)
    assert s.asked and all(U._allowed(u) for u, _h in s.asked)


def test_first_bytes_are_read_by_magic_not_by_the_server_word():
    assert U.first_bytes_kind(ZIP_HEAD) == "zip"
    assert U.first_bytes_kind(b"\x1f\x8b\x08") == "gzip"
    assert U.first_bytes_kind(b"  <?xml version='1.0'?>") == "xml"
    assert U.first_bytes_kind(b"<!DOCTYPE html>") == "html"
    assert U.first_bytes_kind(b"") == "empty"


def test_the_artifact_fits_what_a_person_can_send_back():
    report = U.run(_site(), now=_now)
    report["records"]["cpc_home"]["excerpts"] = ["terms " + "x" * 390] * 1000
    text = U.fit(report)
    assert len(text.encode()) <= U.MAX_REPORT_BYTES
    assert json.loads(text)["excerpts_dropped_to_fit"] > 0


def test_the_gate_paragraph_records_a_decline_as_a_decline():
    report = U.run(_site(**{U.PROBES["legacy_directory"]: _Resp(404)}), now=_now)
    row = U.gate_paragraph(report, "direct")
    assert "DECLINED on its precondition under V1-2" in row and row.startswith("| 2026-12-10 |")


def test_without_online_nothing_is_sent(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(U, "_transport", lambda: "direct")
    built = []
    monkeypatch.setattr(U, "_session", lambda: built.append(1))
    assert U.main(["--out", str(tmp_path / "r.json")]) == 2
    assert not built and not (tmp_path / "r.json").exists()
    assert "Nothing was sent" in capsys.readouterr().err


@pytest.mark.parametrize("transport", ["unknown", "refused"])
def test_an_unreadable_or_refused_transport_sends_nothing_even_with_online(monkeypatch, tmp_path, transport):
    monkeypatch.setattr(U, "_transport", lambda: transport)
    built = []
    monkeypatch.setattr(U, "_session", lambda: built.append(1))
    assert U.main(["--online", "--out", str(tmp_path / "r.json")]) == 2
    assert not built


def test_with_online_the_artifact_and_the_gate_row_are_written(monkeypatch, tmp_path):
    monkeypatch.setattr(U, "_transport", lambda: "direct")
    monkeypatch.setattr(U, "_session", lambda: _site())
    assert U.main(["--online", "--out", str(tmp_path / "r.json"), "--out-md", str(tmp_path / "r.md")]) == 0
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["verdicts"]["padx"] == "keyless"
    assert "row 1001" in (tmp_path / "r.md").read_text(encoding="utf-8")


def test_the_script_imports_no_socket_library_of_its_own():
    text = (ROOT / "scripts" / "uspto_precondition_check.py").read_text(encoding="utf-8")
    for mod in ("import requests", "import httpx", "import urllib.request", "import socket", "from requests"):
        assert mod not in text


def test_a_product_description_that_says_registered_is_not_a_gate():
    desc = json.dumps({"productIdentifier": "PASDL", "productDescription": "Assignments recorded and registered; log in not needed"})
    s = _site(**{U.PROBES["odp_product_api"]: _Resp(200, desc.encode()), U.PROBES["legacy_directory"]: _Resp(404)})
    report = U.run(s, now=_now)
    assert report["records"]["odp_product_api"]["asks_for_key"] is False
    assert report["verdicts"]["padx"] == "inconclusive"


def test_an_api_naming_a_daily_file_is_followed_and_a_backfile_is_not():
    api = {"productFiles": [{"fileDownloadURI": "https://data.uspto.gov/files/pasyr/asb19800101-20241231-01.zip"},
                            {"fileDownloadURI": "https://data.uspto.gov/files/pasdl/ad20261209.zip?sig=SECRET"}]}
    s = _site(**{U.PROBES["odp_product_api"]: _Resp(200, json.dumps(api).encode()),
                 "https://data.uspto.gov/files/pasdl/ad20261209.zip?sig=SECRET": _Resp(206, ZIP_HEAD)})
    report = U.run(s, now=_now)
    assert report["verdicts"]["padx"] == "keyless"
    assert report["records"]["daily_file"]["url"] == "https://data.uspto.gov/files/pasdl/ad20261209.zip"
    assert "SECRET" not in U.fit(report) and not any("asb1980" in u for u, _h in s.asked)


def test_a_malformed_link_or_address_costs_that_link_never_the_run():
    home = _html('<a href="https://[abc/terms">Terms</a> <a href="https://www.cooperativepatentclassification.org:abc/legal">Legal</a>'
                 ' <a href="/legal/terms-of-use">Terms of use</a>')
    s = _site(**{U.PROBES["cpc_home"]: _Resp(200, home)})
    report = U.run(s, now=_now)
    assert report["verdicts"]["cpc_terms"] == "fetched, a person reads it"


def test_page_text_reaches_the_report_printable_only_and_a_cut_page_says_so():
    nasty = _html("<p>Terms of use \u202e reversed \u009b text. Licence " + "x" * 50 + ".</p>")
    s = _site(**{"https://www.cooperativepatentclassification.org/legal/terms-of-use": _Resp(200, nasty + b" " * U.MAX_BODY_BYTES)})
    report = U.run(s, now=_now)
    (page,) = report["cpc_terms_pages"]
    assert page["truncated"] is True
    assert all(ch.isprintable() for e in page["excerpts"] for ch in e)


def test_a_terms_link_whose_text_is_wrapped_in_a_tag_is_still_found():
    home = _html('<a href="/p1"><span>Terms of use</span></a> <a href="/p2"><i></i>Copyright</a>')
    links = U.terms_links(U.PROBES["cpc_home"], home)
    assert [u.rsplit("/", 1)[1] for u in links] == ["p1", "p2"]


def test_pathological_pages_are_scanned_in_linear_time():
    import time

    for page in (b"<" * U.MAX_SCAN_BYTES, b'<a href="x" ' * (U.MAX_SCAN_BYTES // 12), b"<a href=\"/t\">" * (U.MAX_SCAN_BYTES // 13)):
        t0 = time.monotonic()
        U.excerpts(page)
        U.terms_links(U.PROBES["cpc_home"], page)
        assert time.monotonic() - t0 < 3.0


def test_deeply_nested_json_is_unreadable_never_a_crash():
    deep = b"[" * 100_000
    assert U._gate_in_json(deep.decode()) is False
    assert U._file_from_api(deep) is None


@pytest.mark.parametrize("url", [
    "https://api.uspto.gov/other/path#/ad20250101.zip",
    "https://data.uspto.gov/files/pasyr.zip;/ad20250101.zip",
])
def test_a_daily_name_outside_the_requested_path_is_not_taken(url):
    assert U._file_from_api(json.dumps({"fileDownloadURI": url}).encode()) is None


@pytest.mark.parametrize("location", ["http://bulkdata.uspto.gov/data/x.zip", "https://bulkdata.uspto.gov:8443/x.zip", "https://[::1"])
def test_a_refused_redirect_that_is_not_another_host_reads_inconclusive_not_gated(location):
    s = _site(**{FILE: _Resp(302, headers={"Location": location})})
    report = U.run(s, now=_now)
    rec = report["records"]["daily_file"]
    assert rec["left_for_host"] is None and rec["error"].startswith("redirect refused")
    assert report["verdicts"]["padx"] != "gated"


def test_a_body_exactly_at_the_cap_that_ended_is_not_marked_cut():
    exact = _html("Terms of use.")
    exact = exact + b" " * (U.MAX_BODY_BYTES - len(exact))
    s = _site(**{"https://www.cooperativepatentclassification.org/legal/terms-of-use": _Resp(200, exact)})
    (page,) = U.run(s, now=_now)["cpc_terms_pages"]
    assert page["truncated"] is False
