"""Row 409 (R826 condition (1) follow-up): the article list, its exact count and the query synthesis say "lower bound" while
the segment set is closed with files, and stay exact on a store without segments.

While no segment set is open and segment files exist (``corpus_files.segments_closed_with_files``), these read the shared
file alone. The list then says ``total_exact: false`` with ``segments_unread: 1`` (how many files is not known), the count
says it was not made over every file (``reason: "segments"``, so the page keeps "At least N"), and the synthesis names the
files as not covered (``segments_not_covered: 1``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import src.database.segment_search as segsearch
from src.database import segment_open
from tests.test_analysis_total_cap_row511 import CAP, client  # noqa: F401  (the fixture)
from tests.test_search_exact_total_row569 import _synth


@pytest.fixture()
def closed(monkeypatch):
    """The set closed (a lock, the files released after a restore or encrypt) after a registry read that found segments."""
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", True)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", False)
    # Docket row 765: the closed-after-read branch of ``segments_closed_with_files`` by construction (the registry WAS read
    # and found segments), never by what an earlier fixture happened to read; the folder is then not looked at.
    monkeypatch.setattr(segment_open, "_REGISTRY_EVER_READ", True)
    monkeypatch.setattr(segment_open, "segment_files_present", lambda: pytest.fail("the registry was read: no folder listing"))
    assert segsearch.active() is None and segment_open.segments_closed()


@pytest.fixture()
def never_read(monkeypatch, tmp_path):
    """Docket rows 721 and 765: a process that has not read the segment registry yet (the window before the first
    background open), with one segment file in the corpus folder. The file's name decides alone; it is never opened."""
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_EVER_READ", False)
    folder = tmp_path / "corpus-never-read"
    folder.mkdir()
    (folder / "seg-1.db").write_bytes(b"")
    monkeypatch.setattr(segment_open, "corpus_folder", lambda: folder)
    assert segsearch.active() is None and segment_open.segment_files_present()
    return folder


def _list(client):  # noqa: F811
    r = client.get("/api/articles", params={"query": "exact"})
    assert r.status_code == 200, r.text
    return r.json()


def _count(client):  # noqa: F811
    r = client.get("/api/articles/count", params={"query": "exact"})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_list_read_while_the_set_is_closed_is_a_lower_bound(client, closed):  # noqa: F811
    d = _list(client)
    assert d["total"] == CAP
    assert d["total_exact"] is False and d["segments_unread"] == 1 and "segments" not in d
    assert "candidate_cap" not in d, "not capped: the lower bound is the closed files', never the cap's"


def test_the_list_without_segments_stays_exact(client):  # noqa: F811
    d = _list(client)
    assert d["total"] == CAP and d["total_exact"] is True and "segments_unread" not in d


def test_the_count_while_the_set_is_closed_is_not_made(client, closed):  # noqa: F811
    assert _count(client) == {"total": None, "total_exact": False, "reason": "segments"}


def test_the_count_without_segments_stays_exact(client):  # noqa: F811
    assert _count(client) == {"total": CAP, "total_exact": True}


def test_before_the_first_registry_read_a_segment_file_makes_the_list_a_lower_bound(client, never_read):  # noqa: F811
    d = _list(client)
    assert not segment_open._REGISTRY_EVER_READ, "the request read no registry: the never-read branch answered"
    assert d["total"] == CAP
    assert d["total_exact"] is False and d["segments_unread"] == 1 and "segments" not in d


def test_before_the_first_registry_read_a_segment_file_stops_the_count(client, never_read):  # noqa: F811
    assert _count(client) == {"total": None, "total_exact": False, "reason": "segments"}
    assert not segment_open._REGISTRY_EVER_READ


def test_before_the_first_registry_read_a_segment_file_makes_the_synthesis_a_lower_bound(client, monkeypatch, never_read):  # noqa: F811
    d = _synth(client, monkeypatch, {"query": "exact"})
    assert d["total_exact"] is False and d["segments_not_covered"] == 1 and "candidate_cap" not in d


def test_before_the_first_registry_read_a_folder_without_segment_files_stays_exact(client, never_read):  # noqa: F811
    (never_read / "seg-1.db").unlink()
    d = _list(client)
    assert d["total"] == CAP and d["total_exact"] is True and "segments_unread" not in d
    assert _count(client) == {"total": CAP, "total_exact": True}


def test_a_set_that_opens_while_the_list_reads_makes_it_a_lower_bound(client, monkeypatch):  # noqa: F811
    """The search found no set open, and one is open when the payload is made: the read left its files out."""
    import src.api.main as main_mod

    real = main_mod._query_articles

    def opening(db, **kw):
        out = real(db, **kw)  # read with no set
        segs = [SimpleNamespace(seg_no=1, id_lo=10**9, id_hi=10**9 + 9, generation=1)]
        monkeypatch.setattr(segsearch, "active", lambda: SimpleNamespace(segments=segs))
        return out

    monkeypatch.setattr(main_mod, "_query_articles", opening)
    d = _list(client)
    assert d["total_exact"] is False and d["segments_unread"] == 1


def test_the_page_keeps_at_least_when_the_count_is_not_made():
    """The count's not-exact answer keeps the lower bound on the page: only ``total_exact === true`` removes it."""
    from tests.js_source_helper import function_source, read_static

    src = function_source(read_static("app-analysis.js"), "_fillExactTotal")
    assert 'd.total_exact === true && typeof d.total === "number"' in src
    assert "the full count could not be made" in src


def test_the_synthesis_of_a_query_while_the_set_is_closed_is_a_lower_bound(client, monkeypatch, closed):  # noqa: F811
    d = _synth(client, monkeypatch, {"query": "exact"})
    assert d["total_exact"] is False and d["segments_not_covered"] == 1 and "candidate_cap" not in d


def test_the_synthesis_with_an_unread_registry_and_no_segment_file_stays_exact(client, monkeypatch, tmp_path):  # noqa: F811
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", True)
    monkeypatch.setattr(segment_open, "corpus_folder", lambda: tmp_path / "corpus-none")
    d = _synth(client, monkeypatch, {"query": "exact"})
    assert d["total_exact"] is True and "segments_not_covered" not in d
