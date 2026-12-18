"""Row 1066 (audit D5-5): the events catalogue is parsed with the shared safe loader (libyaml when present).

The first omnibar query read the catalogue on the request with PyYAML's pure-Python loader. The shared loader is a speed
choice, never a safety one (src/utils/safe_yaml.py): these tests pin that the catalogue reads the same, and that a
malformed or too-deep file is still the honest ``unreadable`` state rather than an exception.
"""

from __future__ import annotations

import yaml

from src.events import catalog


def test_the_catalogue_reads_the_same_values_as_the_pure_loader():
    catalog._clear_caches()
    try:
        raw, state = catalog._read_catalogue()
        assert state == {"state": "present"}
        assert raw == yaml.safe_load(catalog.CATALOG_PATH.read_text("utf-8"))
    finally:
        catalog._clear_caches()


def test_a_too_deep_or_malformed_file_is_unreadable_not_raised(tmp_path, monkeypatch):
    for body in ("events: [" * 400 + "]" * 400, "events: [unclosed\n  - x: : :"):
        p = tmp_path / "world_events.yml"
        p.write_text(body, "utf-8")
        monkeypatch.setattr(catalog, "CATALOG_PATH", p)
        catalog._clear_caches()
        try:
            raw, state = catalog._read_catalogue()
            assert raw == {} and state["state"] == "unreadable", state
        finally:
            catalog._clear_caches()
