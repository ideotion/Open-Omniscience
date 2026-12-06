"""Row 792: ``GET /api/briefing`` answers an unchanged poll with 304 and no work, and reads the corpus once per generation.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Home polls the route every 15 s. A field instance answered it 2,275 times in 11.9 h at a median 2.2 s, each answer the
whole body plus an article count and a min/max of the dates. These tests drive the route through the app on a file-backed
store (the corpus generation needs a pool of interchangeable connections) and count the SQL statements a poll issues.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from src.api.main import app
from src.database.models import Article, Base, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

URL = "/api/briefing?target_lang=en"


class _Env:
    def __init__(self, client, engine, sessions, starts):
        self.client, self.engine, self.sessions, self.starts = client, engine, sessions, starts

    def statements(self, call):
        seen: list[str] = []

        def _rec(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            seen.append(" ".join(statement.split()))

        event.listen(self.engine, "before_cursor_execute", _rec)
        try:
            out = call()
        finally:
            event.remove(self.engine, "before_cursor_execute", _rec)
        return seen, out

    def add_article(self, n: int) -> None:
        with self.sessions() as s:
            src = s.query(Source).first()
            s.add(Article(url=f"https://w.test/{n}", canonical_url=f"https://w.test/{n}", source_id=src.id, title=f"t {n}",
                          content="harbour", hash=f"w{n:063d}", published_at=datetime(2026, 1, 1) + timedelta(days=n),
                          language="en"))
            s.commit()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from src.api import briefing as api
    from src.briefing import service
    from src.briefing.card import BUCKETS

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, future=True)
    with sessions() as s:
        s.add(Source(name="Wire", domain="wire.test"))
        s.commit()

    def _db():
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    starts: list[int] = []
    monkeypatch.setattr(service, "_ensure_background_refresh", lambda: starts.append(1))  # no producer thread in a test
    monkeypatch.setattr(service, "_poll_memo", {"generation": None, "count": None, "tier": None}, raising=False)
    monkeypatch.setattr(api, "_TAGS", {}, raising=False)
    out = _Env(None, engine, sessions, starts)
    for n in range(3):
        out.add_article(n)
    service._write_cache({
        "version": service.CACHE_VERSION, "generated_at": datetime.now(UTC).isoformat(), "article_count": 3,
        "stoplist": service._stoplist_fingerprint(),
        "cards": [{"id": "c1", "bucket": BUCKETS[0], "title": "one"}, {"id": "c2", "bucket": BUCKETS[0], "title": "two"}],
    })
    app.dependency_overrides[get_db] = _db
    with TestClient(app) as client:
        out.client = client
        yield out
    app.dependency_overrides.clear()
    engine.dispose()


def test_an_unchanged_poll_is_a_304_with_no_body_and_no_recompute(env, monkeypatch):
    from src.api import briefing as api
    from src.briefing import service

    first = env.client.get(URL)
    assert first.status_code == 200 and first.json()["count"] == 2
    tag = first.headers.get("etag")
    assert tag and tag.startswith('"') and tag.endswith('"')
    assert first.headers.get("cache-control") == "no-store"
    assert not env.starts, "the fixture's feed is current: no refresh is owed"

    built: list[str] = []
    for mod, name in ((service, "_present"), (service, "get_briefing"), (api, "_annotate_card_terms")):
        real = getattr(mod, name)
        monkeypatch.setattr(mod, name, lambda *a, _real=real, _name=name, **k: (built.append(_name), _real(*a, **k))[1])

    seen, again = env.statements(lambda: env.client.get(URL, headers={"If-None-Match": tag}))
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers.get("etag") == tag
    assert built == [], f"the unchanged poll built its answer again: {built}"
    assert seen == [], f"the unchanged poll ran SQL: {seen}"

    weak = env.client.get(URL, headers={"If-None-Match": f'"other", W/{tag}'})
    assert weak.status_code == 304, "a list of tags and the weak form match too"


def test_a_write_by_another_connection_ends_the_304(env):
    first = env.client.get(URL)
    tag = first.headers["etag"]
    assert env.client.get(URL, headers={"If-None-Match": tag}).status_code == 304
    env.add_article(10)
    after = env.client.get(URL, headers={"If-None-Match": tag})
    assert after.status_code == 200
    assert after.headers["etag"] != tag
    assert after.json()["corpus_tier"]["articles"] == 4, "the count of the new generation, not the remembered one"
    assert env.client.get(URL, headers={"If-None-Match": after.headers["etag"]}).status_code == 304


def test_a_dismissal_and_a_rewritten_cache_end_the_304(env):
    from src.briefing import service

    tag = env.client.get(URL).headers["etag"]
    assert env.client.post("/api/briefing/dismiss", json={"id": "c1"}).status_code == 200
    after = env.client.get(URL, headers={"If-None-Match": tag})
    assert after.status_code == 200 and after.json()["count"] == 1
    tag2 = after.headers["etag"]
    assert tag2 != tag

    payload = service._read_cache()
    payload["cards"] = payload["cards"][:1]
    service._write_cache(payload)
    rewritten = env.client.get(URL, headers={"If-None-Match": tag2})
    assert rewritten.status_code == 200 and rewritten.json()["total"] == 1


def test_the_tag_belongs_to_one_language_and_one_view(env):
    tag = env.client.get(URL).headers["etag"]
    other = env.client.get("/api/briefing?target_lang=fr", headers={"If-None-Match": tag})
    assert other.status_code == 200 and other.headers["etag"] != tag
    with_dismissed = env.client.get(URL + "&include_dismissed=true", headers={"If-None-Match": tag})
    assert with_dismissed.status_code == 200
    assert env.client.get(URL, headers={"If-None-Match": tag}).status_code == 304, "the first view's tag still stands"


def test_force_is_never_conditional(env):
    tag = env.client.get(URL).headers["etag"]
    forced = env.client.get(URL + "&force=true", headers={"If-None-Match": tag})
    assert forced.status_code == 200 and "etag" not in forced.headers
    assert env.starts == [1], "force starts the refresh, as before"


def test_the_304_path_still_starts_the_refresh_a_stale_feed_is_owed(env, monkeypatch):
    from src.briefing import service

    tag = env.client.get(URL).headers["etag"]
    assert not env.starts
    monkeypatch.setattr(service, "_marker_wants_refresh", lambda payload: True)  # a stale cause that changes no file
    again = env.client.get(URL, headers={"If-None-Match": tag})
    assert env.starts == [1], "the conditional poll skipped the staleness check"
    assert again.status_code == 304  # the stand-in started nothing, so the refresh state is the one already served


def test_a_changed_refresh_state_ends_the_304(env, monkeypatch):
    from src.briefing import service

    tag = env.client.get(URL).headers["etag"]
    monkeypatch.setitem(service._refresh_state, "refreshing", True)
    moved = env.client.get(URL, headers={"If-None-Match": tag})
    assert moved.status_code == 200 and moved.json()["refreshing"] is True


def test_full_answers_read_the_corpus_once_per_generation(env):
    def corpus_reads(seen):
        return [q for q in seen if "FROM articles" in q and ("count(" in q.lower() or "min(" in q.lower())]

    seen1, r1 = env.statements(lambda: env.client.get(URL))
    assert r1.status_code == 200
    assert len(corpus_reads(seen1)) == 2, seen1  # the count and the min/max of the dates
    seen2, r2 = env.statements(lambda: env.client.get(URL))
    assert r2.status_code == 200 and r2.json()["corpus_tier"] == r1.json()["corpus_tier"]
    assert corpus_reads(seen2) == [], f"nothing was written, yet the corpus was read again: {corpus_reads(seen2)}"
    env.add_article(20)
    seen3, r3 = env.statements(lambda: env.client.get(URL))
    assert len(corpus_reads(seen3)) == 2 and r3.json()["corpus_tier"]["articles"] == 4
