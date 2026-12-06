"""Row 804: a publication time written without a UTC offset is read in the source's zone when that zone is certain.

Before, it was kept as written and read as UTC, so every such article east of UTC came out hours late. Synthetic pages and
sources only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.ingest import extract as ex
from src.ingest import publish_zone
from src.ingest.publish_zone import place_naive_publish_time


@pytest.mark.parametrize("country,local,expected", [
    ("jp", datetime(2026, 11, 14, 10, 23, 45), datetime(2026, 11, 14, 1, 23, 45)),  # one zone, +09:00
    ("JP", datetime(2026, 11, 14, 6, 0), datetime(2026, 11, 13, 21, 0)),  # the day before in UTC
    ("fi", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 8, 0)),  # winter, +02:00
    ("fi", datetime(2026, 7, 14, 10, 0), datetime(2026, 7, 14, 7, 0)),  # summer, +03:00
    ("my", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 2, 0)),  # two zones, the same offset
    ("br", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),  # several offsets: as written
    ("us", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),
    ("id", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),
    ("fi", datetime(2026, 10, 25, 3, 30), datetime(2026, 10, 25, 3, 30)),  # repeated at the clock change: ambiguous
    ("fi", datetime(2026, 3, 29, 3, 30), datetime(2026, 3, 29, 3, 30)),  # skipped at the clock change
    ("jp", datetime(2026, 11, 14), datetime(2026, 11, 14)),  # a day without a time is never moved
    (None, datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),
    ("zz", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),
    ("int", datetime(2026, 11, 14, 10, 0), datetime(2026, 11, 14, 10, 0)),
])
def test_the_zone_is_applied_only_when_certain(country, local, expected):
    placed = place_naive_publish_time(local, country)
    assert placed == expected and placed.tzinfo is None


@pytest.mark.parametrize("fetched_at,expected", [
    # Argentina, -03:00: 10:23:45 local is 13:23:45 UTC, which is after a fetch at 11:00 UTC -> kept as written
    (datetime(2026, 11, 14, 11, 0, tzinfo=UTC), datetime(2026, 11, 14, 10, 23, 45)),
    (datetime(2026, 11, 14, 11, 0), datetime(2026, 11, 14, 10, 23, 45)),  # a naive fetch time is UTC too
    # fetched at 20:00 UTC: the reading is in the past -> shifted
    (datetime(2026, 11, 14, 20, 0, tzinfo=UTC), datetime(2026, 11, 14, 13, 23, 45)),
    # within the five minutes of clock skew -> shifted
    (datetime(2026, 11, 14, 13, 20, tzinfo=UTC), datetime(2026, 11, 14, 13, 23, 45)),
    # six minutes past the fetch -> kept as written
    (datetime(2026, 11, 14, 13, 17, 45, tzinfo=UTC), datetime(2026, 11, 14, 10, 23, 45)),
    (None, datetime(2026, 11, 14, 13, 23, 45)),
])
def test_never_shifted_to_later_than_the_fetch(fetched_at, expected):
    assert place_naive_publish_time(datetime(2026, 11, 14, 10, 23, 45), "ar", fetched_at=fetched_at) == expected


def test_no_zone_table_changes_nothing(monkeypatch):
    monkeypatch.setattr(publish_zone, "_country_zones", lambda: {})
    assert place_naive_publish_time(datetime(2026, 11, 14, 10, 0), "jp") == datetime(2026, 11, 14, 10, 0)


def test_none_stays_none():
    assert place_naive_publish_time(None, "jp") is None


BODY = "<p>" + "A sentence of a real article body that runs long enough to be kept. " * 20 + "</p>"


@pytest.mark.parametrize("stated,without_offset", [
    ("2026-11-14T10:23:45", True),
    ("2026-11-14T10:23:45+09:00", False),
    ("2026-11-14T10:23:45Z", False),
])
def test_extraction_says_when_the_offset_was_missing(stated, without_offset):
    html = (
        f'<html><head><title>T</title><meta property="article:published_time" content="{stated}"></head>'
        f"<body><article><h1>Title here</h1>{BODY}</article></body></html>"
    )
    doc = ex.extract_article(html, url="https://example.test/news/a-story")
    assert doc is not None and doc.published_at is not None
    assert doc.published_without_offset is without_offset


def _store(monkeypatch, *, country, published_at, without_offset, fetched_at=None):
    from src.ingest import pipeline
    from src.ingest.extract import ExtractedDoc

    text = "A sentence of a real article body that runs long enough to be kept here. " * 10
    doc = ExtractedDoc(
        title="Ministers agree a new budget", text=text, published_at=published_at, language="ja", author=None,
        canonical_url=None, published_without_offset=without_offset,
    )
    monkeypatch.setattr(pipeline, "extract_article", lambda html, url=None: doc)
    monkeypatch.setattr(pipeline, "_exists", lambda *a, **k: False)
    staged: list = []
    batch = SimpleNamespace(has_hash=lambda h: False, stage=lambda *a, **k: staged.append(a))
    source = SimpleNamespace(id=1, name="Example", domain="example.test", language="ja", country=country)
    url = "https://example.test/2026/11/budget"
    fetched = SimpleNamespace(
        content="<html></html>", final_url=url, requested_url=url, server_ip=None, server_ip_reason=None,
        fetched_at=fetched_at,
    )
    pipeline.store_fetched(None, source, fetched, batch=batch)
    assert staged
    return staged[0][1].published_at


def test_the_pipeline_reads_a_time_without_offset_in_the_source_zone(monkeypatch):
    assert _store(
        monkeypatch, country="jp", published_at=datetime(2026, 11, 14, 10, 23), without_offset=True,
    ) == datetime(2026, 11, 14, 1, 23)


@pytest.mark.parametrize("fetched_at,expected", [
    (datetime(2026, 11, 14, 11, 0, tzinfo=UTC), datetime(2026, 11, 14, 10, 23, 45)),
    (datetime(2026, 11, 14, 20, 0, tzinfo=UTC), datetime(2026, 11, 14, 13, 23, 45)),
])
def test_the_pipeline_never_shifts_a_time_past_the_fetch(monkeypatch, fetched_at, expected):
    assert _store(
        monkeypatch, country="ar", published_at=datetime(2026, 11, 14, 10, 23, 45), without_offset=True,
        fetched_at=fetched_at,
    ) == expected


def test_the_pipeline_leaves_a_time_that_had_an_offset(monkeypatch):
    assert _store(
        monkeypatch, country="jp", published_at=datetime(2026, 11, 14, 10, 23), without_offset=False,
    ) == datetime(2026, 11, 14, 10, 23)


def test_the_pipeline_leaves_a_time_from_a_source_without_a_country(monkeypatch):
    assert _store(
        monkeypatch, country=None, published_at=datetime(2026, 11, 14, 10, 23), without_offset=True,
    ) == datetime(2026, 11, 14, 10, 23)


def test_the_zone_list_is_read_from_the_system_when_tzdata_is_absent(monkeypatch, tmp_path):
    (tmp_path / "zone.tab").write_text("# comment\nJP\t+353916+1394441\tAsia/Tokyo\n", encoding="utf-8")

    def no_tzdata(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(publish_zone.resources, "files", no_tzdata)
    monkeypatch.setattr(publish_zone.zoneinfo, "TZPATH", (str(tmp_path),))
    publish_zone._country_zones.cache_clear()
    try:
        assert publish_zone._country_zones() == {"JP": ("Asia/Tokyo",)}
    finally:
        publish_zone._country_zones.cache_clear()
