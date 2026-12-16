"""R1046 (docket row 1090): a signed or exported file built from the library covers every part of it or is refused.

With the library split into the main file and segment files, each surface below still reads the main file only, so it is
refused with the reason (409, ``reason: library_split``, a translated sentence) instead of leaving articles out in silence.
With one file (every library today) nothing changes: the gate is not reached past ``library_is_split() is False``.
The surfaces that DO cover every part (the article export, the volume backup) are not gated, and a test pins the first.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.analytics import split_gate
from src.api.main import app, limiter

ROOT = Path(__file__).resolve().parents[1]

GATED = [
    ("post", "/api/reports/evidence", {"json": {"query": "harbour"}}),
    ("post", "/api/reports/evidence/plan", {"json": {"query": "harbour"}}),
    ("post", "/api/reports/methods", {"json": {"query": "harbour"}}),
    ("post", "/api/claims/trail-bundle", {"json": {"claim": "the harbour closed"}}),
    ("post", "/api/bulletin/generate", {}),
    ("get", "/api/bulletin/editions/x.json/annexes", {}),
    ("post", "/api/bulletin/evidence/plan", {}),
    ("post", "/api/bulletin/evidence/build", {"params": {"dest": "/nonexistent"}}),
    ("get", "/api/links/export.graphml", {}),
    ("get", "/api/links/export.json", {}),
    ("get", "/api/bulletin/editions/x.json/export-privacy", {}),
    ("get", "/api/diagnostics/source-samples", {}),
    ("get", "/api/diagnostics/keywords", {}),
]


@pytest.fixture()
def client():
    limiter.reset()
    with TestClient(app) as c:
        yield c
    limiter.reset()


@pytest.mark.parametrize(("method", "path", "kw"), GATED)
def test_a_split_library_refuses_each_main_file_only_artefact_with_the_reason(client, monkeypatch, method, path, kw):
    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    r = getattr(client, method)(path, headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}, **kw)
    assert r.status_code == 409, (path, r.status_code, r.text[:300])
    d = r.json()["detail"]
    assert d == {"error": split_gate.REFUSAL, "i18n": True, "reason": "library_split"}, path


def test_the_plain_snapshot_download_is_refused_with_the_backup_reason(client, monkeypatch):
    """Review of #2694: GET /api/database/backup copies the main file only, like the encrypted backup."""
    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    r = client.get("/api/database/backup", headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 409, r.text[:300]
    assert r.json()["detail"]["error"] == split_gate.REFUSAL_BACKUP


def test_an_error_while_looking_counts_as_split(monkeypatch, caplog):
    """Fails closed: any error inside the check refuses with the reason (never a 500, never a file with a gap)."""
    from fastapi import HTTPException

    from src.database import segment_search

    def boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(segment_search, "active", boom)
    with caplog.at_level("WARNING", logger="src.analytics.split_gate"):
        assert split_gate.library_is_split() is True
    assert "RuntimeError" in caplog.text and "registry unreadable" not in caplog.text, "class name only, never the text"
    with pytest.raises(HTTPException) as e:
        split_gate.refuse_when_split()
    assert e.value.status_code == 409 and e.value.detail["reason"] == "library_split"


def test_the_bundle_member_and_the_timing_probe_say_not_made_instead_of_an_error(monkeypatch):
    """Review of #2694: the all-diagnostics bundle and the performance report call the keyword log directly."""
    import inspect

    import src.api.diagnostics.bundle as b
    import src.api.diagnostics.performance as perf

    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    m = b._split_member()
    assert m == {"not_made": "library_split", "reason": split_gate.REFUSAL, "covers": "nothing (refused, see reason)",
                 "bundle_note": "not made: " + split_gate.REFUSAL}
    monkeypatch.setattr(split_gate, "library_is_split", lambda: False)
    assert b._split_member() is None
    assert "_split_member() or keyword_log(" in inspect.getsource(b)
    assert "kw_declined is None and library_is_split()" in inspect.getsource(perf)


def test_the_field_data_press_skips_a_split_refusal_and_saves_the_rest():
    """Review of #2694: a 409 library_split skips that export with the reason; the press goes on."""
    js = (ROOT / "src" / "static" / "app-diagnostics.js").read_text(encoding="utf-8")
    assert js.count("if (await splitRefusal(r, ") == 2
    assert 'd.reason !== "library_split"' in js and 'tf("Not saved: {names}."' in js


def test_the_encrypted_backup_names_the_backup_that_carries_every_part(client, monkeypatch):
    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    r = client.post("/api/safety/backup/encrypted", json={"passphrase": "x" * 20},
                    headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 409, r.text[:300]
    assert r.json()["detail"]["error"] == split_gate.REFUSAL_BACKUP


def test_a_one_file_library_is_never_refused_for_this_reason():
    """The gate answers False for a library with no segment file, so nothing it guards is refused for that reason."""
    assert split_gate.library_is_split() is False
    split_gate.refuse_when_split()
    split_gate.refuse_when_split(backup=True)


def test_the_article_export_covers_every_part_and_is_not_gated():
    import inspect

    import src.api.main as main_mod

    src = inspect.getsource(main_mod.export_articles)
    assert "refuse_when_split" not in src and "coverage=export_cov" in src


def test_each_gated_route_calls_the_gate_before_reading():
    import inspect
    import sys

    import src.api.bulletin as bulletin
    import src.api.claims as claims
    import src.api.diagnostics.keywords as dkw
    import src.api.diagnostics.source_samples  # noqa: F401  (the package re-exports a function of the same name)
    import src.api.link_analysis as links
    import src.api.reporting as reporting
    import src.api.safety as safety

    samples = sys.modules["src.api.diagnostics.source_samples"]
    for fn in (reporting.export_evidence, reporting.plan_evidence, reporting.export_methods, claims.claim_trail_bundle,
               bulletin.generate, bulletin.annexes, bulletin.evidence_plan_route, bulletin.evidence_build_route,
               links.export_graph_graphml, links.export_graph_json, bulletin.export_privacy_route,
               samples.source_samples, dkw.keyword_log, safety.encrypted_backup):
        body = inspect.getsource(fn)
        assert "refuse_when_split(" in body, fn.__name__
        # first: before any read of the library, any key, any file written
        gate = body.index("refuse_when_split(")
        for reader in ("db.", "search_ids(", "_citation_graph", "load_or_create_signing_key", "build_", "persist_", "open("):
            at = body.find(reader, body.index('"""', body.index('"""') + 3) + 3 if '"""' in body else 0)
            assert at == -1 or at > gate, (fn.__name__, reader)


def test_the_refusals_are_translated_in_every_language_and_the_page_shows_them_translated():
    for f in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        for key in (split_gate.REFUSAL, split_gate.REFUSAL_BACKUP):
            assert d.get(key), (f.name, key[:40])
    core = (ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    assert "if (d.i18n && typeof msg === \"string\" && window.OOI18N && OOI18N.t) msg = OOI18N.t(msg);" in core


def test_the_diagnostics_count_says_which_parts_it_read(monkeypatch):
    import src.api.diagnostics.bundle as b

    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    assert b._library_split() is True
    monkeypatch.setattr(split_gate, "library_is_split", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert b._library_split() is True, "unknown is said as split, never as whole"


def test_a_segment_file_in_the_folder_counts_as_split_whatever_the_last_registry_read_said(tmp_path, monkeypatch):
    """Security read 1: a process that read the registry once (no segment) and then saw an import seal one, with no reopen
    since, must still refuse. The folder decides when nothing else says split."""
    from src.database import segment_open

    folder = tmp_path / "corpus"
    folder.mkdir()
    monkeypatch.setattr(segment_open, "corpus_folder", lambda: folder)
    monkeypatch.setattr(segment_open, "_REGISTRY_EVER_READ", True)
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    assert split_gate.library_is_split() is False
    (folder / "seg-1.db").write_bytes(b"")
    assert split_gate.library_is_split() is True
