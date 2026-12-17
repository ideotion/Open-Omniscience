"""Row 1081 (R1040): "Remove imported newsletters" reaches the main part of the library only, so while another part holds an
imported newsletter (or a part cannot be read) it removes nothing and says why; a library in one file is unchanged."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src.ingest import email as em


def _part(rows: list[tuple[str, int | None, str | None]] | None):
    if rows is None:
        cons = None
    else:
        cons = sqlite3.connect(":memory:")
        cons.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, canonical_url TEXT, source_id INT, newsletter_attached_via TEXT)")
        cons.executemany("INSERT INTO articles (canonical_url, source_id, newsletter_attached_via) VALUES (?, ?, ?)", rows)

    @contextmanager
    def borrow(_n):
        yield cons

    return SimpleNamespace(segments=[SimpleNamespace(seg_no=1)], borrow=borrow)


class _Q:
    def __init__(self, ids):
        self.ids = ids

    def filter(self, *_a):
        return [(i,) for i in self.ids]


@pytest.fixture()
def split(monkeypatch):
    from src.analytics import split_gate
    from src.database import segment_open, segment_search

    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    monkeypatch.setattr(segment_open, "segment_file_numbers", lambda: frozenset({1}))

    def use(part):
        monkeypatch.setattr(segment_search, "active", lambda: part)

    return use


def _session(bucket_ids):
    return SimpleNamespace(query=lambda *_a: _Q(bucket_ids))


def test_one_file_library_is_unchanged(monkeypatch):
    from src.analytics import split_gate

    monkeypatch.setattr(split_gate, "library_is_split", lambda: False)
    assert em.newsletters_in_parts(_session([5])) is False


def test_a_part_with_a_bucket_article_refuses(split):
    split(_part([("https://x.test/1", 5, None)]))
    assert em.newsletters_in_parts(_session([5])) is True


def test_a_part_with_an_attached_newsletter_refuses(split):
    split(_part([(em.EMAIL_CANONICAL_LO + "a", 9, "bbc.com")]))
    assert em.newsletters_in_parts(_session([])) is True


def test_a_part_without_newsletters_lets_it_run(split):
    split(_part([("https://x.test/1", 9, None)]))
    assert em.newsletters_in_parts(_session([5])) is False


def test_a_part_not_open_refuses(split):
    split(_part(None))
    assert em.newsletters_in_parts(_session([5])) is True


def test_the_route_refuses_with_fixed_words_and_removes_nothing(monkeypatch):
    from fastapi import HTTPException

    from src.api import ingestion

    monkeypatch.setattr(em, "newsletters_in_parts", lambda _db: True)
    monkeypatch.setattr(ingestion, "delete_imported_newsletters", lambda _db: pytest.fail("nothing may be removed"))
    with pytest.raises(HTTPException) as e:
        ingestion.remove_imported_newsletters(SimpleNamespace(confirm=True), db=None)
    assert e.value.status_code == 409 and e.value.detail == em.NEWSLETTERS_IN_PARTS


def test_a_part_being_loaded_refuses_the_removal(monkeypatch):
    """Security read on #2700: a part still loading cannot be read, and may hold a newsletter: refuse, never miss it."""
    from src.analytics import split_gate
    from src.database import segment_write
    from src.ingest import email

    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    monkeypatch.setattr(segment_write, "_BULK_LOADING", {3})
    assert email.newsletters_in_parts(None) is True


def test_a_part_sealed_but_not_yet_in_the_set_refuses_the_removal(split, monkeypatch):
    """Reader C on #2700: an import seals a part before the set reopens; a file the set does not hold is unread: refuse."""
    from src.database import segment_open

    split(_part([("https://x.test/1", 9, None)]))
    monkeypatch.setattr(segment_open, "segment_file_numbers", lambda: frozenset({1, 2}))
    assert em.newsletters_in_parts(_session([5])) is True
    monkeypatch.setattr(segment_open, "segment_file_numbers", lambda: None)  # the folder could not be listed
    assert em.newsletters_in_parts(_session([5])) is True
