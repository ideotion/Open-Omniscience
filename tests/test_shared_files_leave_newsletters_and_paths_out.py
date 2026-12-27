"""Rows 1370 and 1371: a diagnostics file made to be sent names no newsletter sender or subject, no path under a home folder, and no
name typed for merged keywords.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import UTC, datetime

import pytest
import yaml
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.analytics.families import build_families
from src.briefing.typed_text import merges_for_a_file
from src.database.models import Article, Base, Source
from src.monitoring import shared_file_mask as sfm
from src.monitoring.path_tokens import HomePaths
from tests._app_engine import app_sqlite_engine

SENDER, SUBJECT, HOST = "Zq Writer <zqwriter@mail.zqletters.org>", "Zq quiet weekly notes", "zqletters.org"
SECRETS = ("zqwriter", "Zq Writer", "zqletters", SUBJECT, "zq-message", "zq-list", "203.0.113.9")


def _letter(i: int, source_id: int, title: str = SUBJECT) -> Article:
    now = datetime.now(UTC)
    url = f"imap:<zq-message-{i}@{HOST}>"
    return Article(url=url, canonical_url=url, source_id=source_id, title=title, content="words of a letter", hash=f"l{i}",
                   language="en", author=SENDER, server_ip="203.0.113.9", newsletter_list_id=f"zq-list.{HOST}",
                   newsletter_attached_via="new-email-source:public-suffix", published_at=now, created_at=now)


@pytest.fixture
def library(tmp_path, monkeypatch):
    engine = app_sqlite_engine(tmp_path / "w.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, future=True)
    now = datetime.now(UTC)
    with sessions() as s:
        s.add_all([
            Source(id=1, name="Example", domain="example.org"),
            Source(id=2, name=HOST, domain=HOST, enabled=False, source_type="newsletter"),
            Article(id=1, url="https://example.org/a", canonical_url="https://example.org/a", source_id=1, title="A plain title",
                    content="words", hash="a1", language="en", author="Jo Reporter", published_at=now, created_at=now),
        ])
        s.flush()
        s.add_all([_letter(2, 2), _letter(3, 1)])
        s.commit()
    monkeypatch.setattr("src.database.session.SessionLocal", sessions)
    monkeypatch.setenv("HOME", "/home/zquser")
    return sessions


def _none(text: str) -> None:
    assert not [w for w in SECRETS if w.lower() in text.lower()], text


def test_a_source_read_on_the_web_below_a_sender_s_domain_stays_named(library):
    """A newsletter from ``x@site`` is filed under ``site`` while the app reads ``www.site``: the source report must still name that one."""
    now = datetime.now(UTC)
    with library() as s:
        s.add_all([Source(id=7, name="Zq site", domain=f"www.{HOST}", last_crawled_at=now), Source(id=8, name="Zq two", domain=f"two.{HOST}"),
                   # listed only because an article (the newsletter itself, perhaps) links there, or holding letters alone: never read
                   Source(id=9, name="cited", domain=f"archive.{HOST}", source_type="cited", enabled=False),
                   Source(id=10, name="letters", domain=f"letters.{HOST}")])
        s.flush()
        s.add_all([_letter(9, 10), Article(id=8, url="https://two.x/a", canonical_url="https://two.x/a", source_id=8, title="Of two", content="w",
                                           hash="a8", language="en", published_at=now, created_at=now)])
        s.commit()
        mask = sfm.SharedFileMask.of(s)
    assert mask.text(f"two.{HOST}") == f"two.{HOST}", "read, though the source does not say when"
    assert mask.text(f"www.{HOST}") == f"www.{HOST}" and mask.text(f"https://WWW.{HOST}/feed.xml") == f"https://WWW.{HOST}/feed.xml"
    for host in (HOST, f"news.{HOST}", f"xwww.{HOST}", f"archive.{HOST}", f"letters.{HOST}"):
        _none(mask.text(f"read {host} and {SENDER}"))


def test_a_newsletter_is_left_out_however_it_reaches_a_value(library):
    with library() as s:
        ids = [i for (i,) in s.query(Article.id).filter(Article.canonical_url.like("imap:%"))]
        mask = sfm.SharedFileMask.of(s)
        given = {
            "sources": [{"domain": HOST, "n": 3}, {"domain": f"news.{HOST}"}, {"domain": "example.org"}],
            "by_domain": {HOST: 1, f"news.{HOST}": 2, "example.org": 5},
            "log": f"could not read https://{HOST}/feed for {SENDER}",
            "card": {"title": f"“{SUBJECT}” is quoted often", "article_ids": ids},
            "cut": {"article_id": ids[0], "title": SUBJECT[:12] + "…"},
            "row": {"url": f"imap:<zq-message-2@{HOST}>", "title": SUBJECT, "author": SENDER, "server_ip": "203.0.113.9"},
            "page": ({"url": f"/api/articles/{ids[1]}/view", "title": SUBJECT},),
            "plain": {"id": 1, "title": "A plain title", "author": "Jo Reporter", "url": "https://example.org/a"},
        }
        before = json.dumps(given)
        said = mask.value(given)
    _none(json.dumps(said, ensure_ascii=False))
    assert json.dumps(given) == before, "the value it is given is not changed"
    assert said["plain"] is given["plain"], "an article from the web is not touched"
    assert said["sources"][0]["domain"] == "(newsletter 1 left out)" and said["sources"][2]["domain"] == "example.org"
    assert sorted(said["by_domain"].values()) == [1, 2, 5], "two keys that read alike stay two"
    assert mask.manifest()["newsletters_checked"] is True


LONG = "Zqharbour whisper: the minister of ports resigns quietly after a long night of talks, and nobody says why"


@pytest.fixture
def mask(library):
    with library() as s:
        s.add_all([_letter(4, 2, LONG), _letter(5, 2, "Test"), _letter(6, 2, LONG[:40] + " again"),
                   _letter(7, 2, "🔥 Zq hot deals this week"), _letter(8, 2, "周刊抓取部长辞职的消息"), _letter(9, 2, "Zq notes,\r\n folded   twice"),
                   _letter(10, 2, "Zq Weekly news"), _letter(11, 2, "Zqzwölfzylindermotorenbauer")])
        s.add(Source(id=3, name="Zq Morning Paper", domain="zqmorning.example", enabled=False, source_type="newsletter"))
        s.commit()
        return sfm.SharedFileMask.of(s)


@pytest.mark.parametrize(("given", "said"), [
    # a subject with no article id beside it, whole and cut short as the cards write it
    (f"Headline ≠ body: {LONG}", "Headline ≠ body: (newsletter subject left out)"),
    (f"Single-source: “{LONG[:80]}”", "Single-source: “(newsletter subject left out)”"),
    (f"Headline ≠ body: {LONG[:67]}…", "Headline ≠ body: (newsletter subject left out)…"),
    (f"copypasta:{LONG[:60]}", "copypasta:(newsletter subject left out)"),
    (f"{LONG[:30]} and then other words", f"{LONG[:30]} and then other words"),
    (f"Identical wording in 3 sources: “{LONG.lower().replace(',', '')[:69]}…”", "Identical wording in 3 sources: “(newsletter subject left out)…”"),
    ("Single-source: “🔥 Zq hot deals this week”", "Single-source: “🔥 (newsletter subject left out)”"),
    ("见 周刊抓取部长辞职的消息震动", "见 (newsletter subject left out)震动"),
    ("見出し周刊抓取部长辞职的消息", "見出し(newsletter subject left out)"),
    ("Zq notes, folded twice", "(newsletter subject left out)"),
    ("a Zqzwo\u0308lfzylindermotorenbauer!", "a (newsletter subject left out)!"),
    ("Zq Weekly newsletter", "Zq Weekly newsletter"),
    ("Test passed: the test is a Test", "Test passed: the test is a Test"),
    # a sender's name goes with its address, and the words around them stay
    (f"could not store the message from {SENDER}: database is locked", "could not store the message from (sender left out): database is locked"),
    ('disk full while storing 1 of 9 from "a new letter" <n@new.example>', "disk full while storing 1 of 9 from (sender left out)"),
    ("refused by the server for <n@new.example>", "refused by the server for (address left out)"),
    ("sqlite3.OperationalError: Failed While Storing Message From <n@new.example>",
     "sqlite3.OperationalError: Failed While Storing Message From (address left out)"),
    ("From: Jo van der Berg <n@new.example>", "From: (sender left out)"),
    ("sent by O'Neil, Jo (n@new.example)", "sent by (sender left out)"),
    ("Jo Smith &lt;n@new.example&gt; wrote", "(sender left out) wrote"),
    # message ids, anywhere
    (["imap:<zq-2@localhost>"], ["imap:(left out)"]),
    ({"imap:<zq-2@localhost>": 1}, {"imap:(left out)": 1}),
    ("cannot index imap:<zq$abc=12/x@localhost> now", "cannot index imap:(left out) now"),
    ("imap: connection refused", "imap: connection refused"),
    # hosts beside other letters and names
    ("zqletters.orgの記事", "(newsletter 1 left out)の記事"),
    ("x_zqletters.org zqletters.org.json", "x_(newsletter 1 left out) (newsletter 1 left out).json"),
    ("read in Zq Morning Paper today", "read in (newsletter 2 left out) today"),
    # a short subject only where a row names its article, and never as a key
    ({"rows": [{"id": 5, "title": "Quake M5"}]}, {"rows": [{"id": 5, "title": "Quake M5"}]}),
    ({"Test": 1, "state": "Test"}, {"Test": 1, "state": "Test"}),
    ({"article_id": 5, "title": "Test"}, {"article_id": 5, "title": "(newsletter subject left out)"}),
    ({"article_id": 2, "author": "Zq Writer", "newsletter_list_id": "zqwriter.list", "server_ip": "203.0.113.9"},
     {"article_id": 2, "author": "(left out)", "newsletter_list_id": "(left out)", "server_ip": "(left out)"}),
])
def test_what_is_left_out_and_what_stays(mask, given, said):
    assert mask.value(given) == said


def test_a_name_that_a_source_on_the_web_has_too_stays(library):
    with library() as s:
        s.add_all([Source(id=3, name="Zq Morning Paper", domain="zqmorning.example", enabled=False, source_type="newsletter"),
                   Source(id=4, name="Zq Morning Paper", domain="paper.example")])
        s.commit()
        assert sfm.SharedFileMask.of(s).value("Zq Morning Paper") == "Zq Morning Paper"


def test_a_publisher_is_found_in_both_spellings_of_its_name(library):
    with library() as s:
        s.add(Source(id=3, name="x", domain="zqbücher.example", enabled=False, source_type="newsletter"))
        s.commit()
        got = sfm.SharedFileMask.of(s).value("zqbücher.example xn--zqbcher-p2a.example")
    assert got.count("(newsletter 2 left out)") == 2, got


def test_a_long_run_of_letters_or_alike_subjects_costs_no_more_than_its_length(library):
    import time

    with library() as s:
        s.add_all([_letter(i, 2, f"The Zq weekly letter to its readers, number {i}") for i in range(100, 1100)])
        s.commit()
        mask = sfm.SharedFileMask.of(s)
    at = time.process_time()
    mask.value("a.b " + "x" * 200_000 + " " + "y-" * 100_000)
    mask.value(" ".join(f"The Zq weekly letter to its readers, number {i}!" for i in range(5_000)))
    assert time.process_time() - at < 10, "a square of the length would take minutes"


def test_an_id_that_is_not_an_articles_blanks_nothing(library):
    with library() as s:
        got = sfm.SharedFileMask.of(s).value({"rows": [{"id": 2, "title": "An event with the number of a newsletter"}]})
    assert got == {"rows": [{"id": 2, "title": "An event with the number of a newsletter"}]}


def test_a_library_that_cannot_be_read_is_said_and_addresses_still_go(library):
    def broken(_statement):
        raise RuntimeError("locked")

    mask = sfm.SharedFileMask(broken)
    assert mask.value({"a": f"from {SENDER}", "article_id": 2})["a"].count("zqwriter") == 0
    assert mask.manifest()["newsletters_checked"] is False


@pytest.mark.parametrize(("text", "said"), [
    ("/home/zquser/backups/monday.zip", "<home>/…/monday.zip"),
    ("cannot open '/media/zquser/USB/b.zip'", "cannot open '<home>/…/b.zip'"),
    (r"C:\Users\Zq User\Documents\b.zip", "<home>/…/b.zip"),
    ("/mnt/c/Users/zq/x/b.zip", "<home>/…/b.zip"),
    ("/media/uploads/2024/a.jpg", "/media/uploads/2024/a.jpg"),
    ("/srv/data/corpus.db", "/srv/data/corpus.db"),
    ("https://example.org/home/zq/x", "https://example.org/home/zq/x"),
    ("about ~5 a/b, 3/4 done", "about ~5 a/b, 3/4 done"),
    ("/api/home/x", "/api/home/x"),
])
def test_only_a_path_that_names_a_person_is_shortened(library, text, said):
    assert HomePaths()(text) == said


def test_a_home_folder_named_like_an_address_goes_with_its_path(library):
    said = sfm.SharedFileMask().text("wrote /home/zq@corp.example/private/case/a.db today")
    assert said == "wrote <home>/…/a.db today"


def test_every_answer_of_the_router_sent_as_a_file_is_masked_and_a_page_is_not(library, tmp_path, monkeypatch):
    from src.api.diagnostics._base import router
    from src.api.shared_file_route import SharedFileRoute

    assert router.route_class is SharedFileRoute
    assert router.routes and all(isinstance(r, SharedFileRoute) for r in router.routes)

    held = {"domain": HOST, "dir": "/home/zquser/x/y.zip"}
    (tmp_path / "r.json").write_text(json.dumps(held), encoding="utf-8")
    (tmp_path / "r.jsonl").write_text(json.dumps(held) + "\nnot json /home/zquser/x\n", encoding="utf-8")
    as_file = {"Content-Disposition": 'attachment; filename="r.json"', "X-OO-Instance": "k"}
    app = FastAPI()
    app.router.route_class = SharedFileRoute
    app.get("/page")(lambda: JSONResponse(held))
    app.get("/json")(lambda: JSONResponse(held, headers=as_file))
    app.get("/text")(lambda: Response(f"{HOST} /home/zquser/x/y.zip", media_type="text/plain", headers=as_file))
    app.get("/yaml")(lambda: Response("a:\n  - b: 1\n", media_type="text/yaml", headers=as_file))
    app.get("/disk")(lambda: FileResponse(tmp_path / "r.json", media_type="application/json", filename="r.json"))
    app.get("/lines")(lambda: FileResponse(tmp_path / "r.jsonl", filename="r.jsonl"))
    app.get("/zip")(lambda: Response(b"PK\x00", media_type="application/zip", headers=as_file))
    with TestClient(app) as c:
        assert c.get("/page").json() == held
        assert c.get("/zip").content == b"PK\x00"
        for path in ("/json", "/text", "/disk", "/lines"):
            r = c.get(path)
            assert r.status_code == 200 and "attachment" in r.headers["content-disposition"], path
            assert HOST not in r.text and "zquser" not in r.text, (path, r.text)
        assert c.get("/json").json() == {"domain": "(newsletter 1 left out)", "dir": "<home>/…/y.zip"}
        assert c.get("/json").headers["x-oo-instance"] == "k"
        assert len(c.get("/lines").text.splitlines()) == 2
        (tmp_path / "r.jsonl").write_bytes(b'{"a": 1}\n{"b": "\xe2\x80')   # cut in the middle of a letter by a crash
        assert c.get("/lines").status_code == 200

        def broken(self, _statement):
            self.checked = False
            return []

        monkeypatch.setattr(sfm.SharedFileMask, "_rows", broken)
        assert c.get("/json").json()["newsletters_checked"] is False, "a library that could not be read is said"
        assert c.get("/text").text.endswith('{"newsletters_checked": false}\n')
        said = c.get("/yaml").text
        assert yaml.safe_load(said) == {"a": [{"b": 1}]} and '# {"newsletters_checked": false}' in said, "still read as YAML"


def test_the_archive_masks_members_markers_journal_and_manifest(library, tmp_path):
    from src.api.diagnostics import bundle

    def fails():
        raise OSError(f"no such file: /home/zquser/x/y.zip for {SENDER}")

    journal = tmp_path / "j.jsonl"
    members = [("a.json", lambda: {"domain": HOST, "d": "/home/zquser/x/y.zip"}), ("b.json", fails),
               ("c.json", lambda: JSONResponse({"domain": HOST}))]
    buf = io.BytesIO()
    with library() as db, zipfile.ZipFile(buf, "w") as zf:
        bundle._write_all_diagnostics_zip(members, zf, journal_path=journal, db=db)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        for name in zf.namelist():
            text = zf.read(name).decode("utf-8")
            _none(text)
            assert "zquser" not in text, name
        assert json.loads(zf.read("a.json")) == {"domain": "(newsletter 1 left out)", "d": "<home>/…/y.zip"}
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["left_out"] == sfm.SAYS and manifest["newsletters_checked"] is True


def test_the_field_data_zips_name_no_newsletter(library, monkeypatch, tmp_path):
    from src.analytics.source_quality import build_quality_report_files
    from src.api.diagnostics.source_samples import build_sample_zip

    with library() as db:
        data, *_ = build_sample_zip(db, after=0, seed=7, cap=190_000)
        files = build_quality_report_files(db, generated_at="2026-12-24T00:00:00")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        files |= {f"samples:{n}": zf.read(n) for n in zf.namelist()}
    for name, body in files.items():
        _none(body.decode("utf-8")) if name != "README.md" else None
    assert any(re.search(rb"\bexample\.org\b", b) for b in files.values()), "a source read on the web stays named"


def test_the_date_log_withholds_the_text_of_a_newsletter(library, monkeypatch):
    from src.api.diagnostics.dates import _text_shown

    row = {"id": 2, "n": 1, "extracted": [{"date": "2026-01-02", "snippet": "zq words"}], "stored_tags": []}
    held = _text_shown(row, "words of a letter", "imap:<a@b>", 5)
    assert held == {"id": 2, "n": 1, "extracted": [{"date": "2026-01-02"}], "stored_tags": [], "content_excerpt": "", "content_truncated": False,
                    "content_withheld": "newsletter"}
    assert _text_shown(row, "words", "https://example.org/a", 3) == {**row, "content_excerpt": "wor", "content_truncated": True}
    monkeypatch.setenv("OO_QUALITY_INCLUDE_NEWSLETTER_TEXT", "1")
    assert _text_shown(row, "words of a letter", "imap:<a@b>", 5)["content_excerpt"] == "words"


def test_a_split_library_is_said_not_to_be_checked(library, monkeypatch):
    monkeypatch.setattr("src.analytics.split_gate.library_is_split", lambda: True)
    with library() as s:
        assert sfm.SharedFileMask.of(s).manifest()["newsletters_checked"] is False


def test_a_name_typed_for_merged_keywords_is_left_out_and_the_groups_stay():
    stored = {
        "oil": {"family_key": "zq secret", "label": "Zq Secret", "kind": None},
        "gas": {"family_key": "zq secret", "label": "Zq Secret", "kind": None},
        "un": {"family_key": "un", "label": "UN", "kind": None}, "u.n.": {"family_key": "un", "label": "UN", "kind": None},
        "iran": {"family_key": "__alone__:iran", "label": None, "kind": None},
    }
    kept = json.dumps(stored)
    said = merges_for_a_file(stored)
    assert "secret" not in json.dumps(said).lower() and json.dumps(stored) == kept
    assert said["un"] == stored["un"] and said["iran"] == stored["iran"], "a group named by its own keyword, and a split, stay"
    items = [{"term": t, "normalized": t, "kind": "term", "mentions": 5, "articles": 2} for t in stored]
    before, after = build_families(items, stored), build_families(items, said)
    assert sorted(sorted(m["term"] for m in f.members) for f in before) == sorted(sorted(m["term"] for m in f.members) for f in after)
