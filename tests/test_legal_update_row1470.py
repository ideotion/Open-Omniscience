"""Row 1470: the legal documents went from 1.0 to 1.1 because 1.0 understated what the app contacts.

An installation that accepted 1.0 is asked again, is told in one sentence what changed, and can say "Not now"; a fresh one meets the
first-launch step as before. Neither answer touches the network consent.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.legal import consent
from src.legal.documents import LEGAL_UI_EN, UI_LANGS, documents_payload, load_ui_strings

ROOT = Path(__file__).resolve().parents[1]
UPDATE_KEYS = ("update_heading", "update_what", "update_same", "update_later_btn")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(consent, "_put_off_version", None)
    return tmp_path


@pytest.fixture
def client(data):
    """The real "/" route and the real legal router, on a bare app (the shared one has a store and a token gate of its own)."""
    from src.api import main
    from src.api.legal import router

    app = FastAPI()
    app.include_router(router)
    app.add_api_route("/", main.read_root)
    return TestClient(app, follow_redirects=False)


def _accept_1_0(data) -> bytes:
    consent.record_consent("1.0", actor="web")
    return (data / "legal_consent.json").read_bytes()


def test_a_1_0_installation_is_asked_and_accepting_ends_it(client, data):
    _accept_1_0(data)
    r = client.get("/?corpus=7")
    assert r.status_code == 307 and r.headers["location"] == "/unlock?corpus=7"
    status = client.get("/api/legal/consent").json()
    assert status["update"] is True and status["required"] is True and status["accepted_version"] == "1.0"
    done = client.post("/api/legal/consent", json={"version": consent.CONSENT_DOC_VERSION}).json()
    assert done["update"] is False and done["required"] is False and done["accepted_version"] == "1.1"
    assert client.get("/").status_code == 200


def test_not_now_records_nothing_and_asks_again_at_the_next_start(client, data, monkeypatch):
    before = _accept_1_0(data)
    status = client.post("/api/legal/consent/later").json()
    assert status["update"] is False and status["required"] is True and status["accepted_version"] == "1.0"
    assert (data / "legal_consent.json").read_bytes() == before
    assert client.get("/").status_code == 200
    monkeypatch.setattr(consent, "_put_off_version", None)  # what a new process starts with
    assert client.get("/").status_code == 307


def test_a_fresh_installation_is_not_told_of_a_change(client, data):
    status = client.get("/api/legal/consent").json()
    assert status["required"] is True and status["update"] is False
    assert client.get("/").status_code == 200
    assert client.post("/api/legal/consent/later").json()["required"] is True, "a first launch cannot be put off"
    assert not (data / "legal_consent.json").exists()


@pytest.mark.parametrize("left", [b"", b"{ not json", b"[]", b'{"version":"1.0"}\x80', b"\xff\xfe{\x00", b"[" * 200_000,
                                  b'{"version":"\\ud800"}', b'{"version":' + b"[" * 900 + b"]" * 900 + b"}"])
def test_a_record_that_no_longer_reads_is_asked_again(client, data, left):
    (data / "legal_consent.json").write_bytes(left)
    assert client.get("/").status_code == 307
    assert client.get("/api/legal/consent").json()["update"] is True
    assert client.post("/api/legal/consent", json={"version": "1.1"}).json()["update"] is False
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("gone", ["DataVolumeMissing", "DataFolderErased"])
def test_a_data_folder_that_is_not_there_never_hides_the_app(client, data, monkeypatch, gone):
    """An unplugged drive, an erase under way: "/" still gives the page, which is what tells the user."""
    from src import paths

    _accept_1_0(data)
    exc = getattr(paths, gone)

    def _gone():
        raise exc.__new__(exc)

    monkeypatch.setattr(consent, "data_dir", _gone)
    assert client.get("/").status_code == 200
    assert client.get("/api/legal/consent").json()["update"] is False


def test_the_terms_command_says_which_version_was_accepted(data, capsys):
    from src.api.main import _terms_cli

    _accept_1_0(data)
    _terms_cli()
    out = capsys.readouterr().out
    assert "version 1.0 accepted" in out and "version 1.1 not accepted yet" in out and "NOT accepted" not in out


def test_the_answers_touch_nothing_but_the_record(client, data):
    from src.ingest import kill_switch_active

    _accept_1_0(data)
    files, offline = {p.name for p in data.rglob("*")}, kill_switch_active()
    client.post("/api/legal/consent/later")
    client.post("/api/legal/consent", json={"version": "1.1"})
    assert {p.name for p in data.rglob("*")} == files and kill_switch_active() == offline


def test_the_console_notice_says_what_changed_only_to_who_accepted_before(data):
    assert consent.UPDATE_NOTICE[1] not in consent.notice_text()
    _accept_1_0(data)
    assert all(line in consent.notice_text() for line in consent.UPDATE_NOTICE)


def test_the_page_says_what_changed_in_every_language():
    seen = {k: set() for k in UPDATE_KEYS}
    for lang in UI_LANGS:
        ui = load_ui_strings(lang)
        assert "1.0" in ui["update_what"], lang
        assert ui["update_later_btn"] in ui["update_same"], f"{lang}: the sentence names another button"
        for k in UPDATE_KEYS:
            seen[k].add(ui[k])
        if lang not in ("en", "fr"):
            own = json.loads((ROOT / "docs" / "legal" / lang / "ui.json").read_text(encoding="utf-8"))
            assert all(own.get(k) for k in UPDATE_KEYS), lang
    assert all(len(v) == len(UI_LANGS) for v in seen.values()), "a language shows another one's text"
    assert set(UPDATE_KEYS) <= set(LEGAL_UI_EN)


def test_every_document_carries_the_version_asked_for():
    for lang in UI_LANGS:
        for doc in documents_payload(lang)["documents"]:
            field = re.findall(r"(?m)^\*\*[^*\n]+\*\*\s*(\d+\.\d+)$", doc["markdown"])
            assert field == [consent.CONSENT_DOC_VERSION], f"{lang}/{doc['id']}: {field}"


def test_the_policy_and_the_manual_name_what_is_sent():
    receivers = ("Crossref", "DOI", "DuckDuckGo", "Open-Meteo", "Wikidata", "OpenTimestamps", "Hugging Face", "SECURITY.md", "Tor")
    for lang in UI_LANGS:
        docs = {d["id"]: d["markdown"] for d in documents_payload(lang)["documents"]}
        assert [r for r in receivers if r not in docs["confidentialite"]] == [], lang
        assert re.search(r"0[.,]1\D", docs["confidentialite"]), f"{lang}: how far the place is rounded"
        notice = re.split(r"(?m)^## [6٦৬]\.", docs["mentions_legales"])
        assert len(notice) == 2 and "](POLITIQUE_DE_CONFIDENTIALITE.md)" in re.split(r"(?m)^## ", notice[1])[0], lang
        manual = ROOT / "docs" / ("USER_MANUAL.md" if lang == "en" else f"i18n/{lang}/USER_MANUAL.md")
        first_page = manual.read_text(encoding="utf-8")[:6000]
        assert all(r in first_page for r in ("Crossref", "DuckDuckGo", "Wikidata", "`docs/SECURITY.md`")), lang


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_page_itself():
    r = subprocess.run(["node", str(ROOT / "tests" / "legal_update_row1470_node_test.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout + r.stderr
