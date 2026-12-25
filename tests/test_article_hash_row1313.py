"""Row 1313 (R1149, R1151): an article's hash decides "this text is already held" only when it is its own text's hash.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.backup import merge as merge_mod
from src.backup.merge import merge_corpus, verify_merge
from src.database.models import Article, ArticleLink, MergeBatch, MetadataAlternate, Source
from src.utils import article_hash as ah
from src.utils.url_utils import generate_content_hash
from tests._app_engine import app_sqlite_engine
from tests.test_merge_engine import _BATCH_META, _build_corpus

REPO = Path(__file__).resolve().parents[1]
TRUE = "The minister resigned on Tuesday after the audit."
FALSE = "The minister was cleared of every charge."
H = generate_content_hash(TRUE)


def _art(n, content, hash_=None, url=None):
    return {"url": url or f"https://s.example/{n}", "source_domain": "s.example", "title": f"t{n}", "content": content,
            "hash": hash_ or generate_content_hash(content)}


def _stores(tmp_path, local, incoming):
    working, staged = tmp_path / "w.db", tmp_path / "s.db"
    _build_corpus(working, [{"domain": "s.example"}], local)
    _build_corpus(staged, [{"domain": "s.example"}], incoming)
    return working, staged


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return {r[0]: r[1:] for r in con.execute("SELECT content, hash, content_multihash, id FROM articles")}
    finally:
        con.close()


def _sql(path, *statements):
    con = sqlite3.connect(path)
    for s in statements:
        con.execute(*s) if isinstance(s, tuple) else con.execute(s)
    con.commit()
    con.close()


def _orm(path, work):
    engine = app_sqlite_engine(path, future=True)
    with sessionmaker(bind=engine, future=True)() as s:
        work(s)
        s.commit()
    engine.dispose()


def _ok(working, staged, batch):
    v = verify_merge(working, staged, batch)
    assert v["sampled_content_mismatches"] == 0 and v["merge_ok"], v


# --- the value itself ---------------------------------------------------------------------------------------------------------------


def test_each_writers_formula_is_known_and_nothing_else_is():
    assert ah.matching_kind(generate_content_hash("a  b"), "a  b") == "normalised"
    assert ah.matching_kind(hashlib.sha256(b"a  b").hexdigest(), "a  b") == "raw"
    u = "hazard://usgs/1"
    of_url = hashlib.sha256(f"{u}\nquake".encode()).hexdigest()
    assert ah.matching_kind(of_url, "quake", u) == "url+content"
    # Only a hazard row may put its address in front of its text.
    assert ah.matching_kind(hashlib.sha256(b"https://x/\nquake").hexdigest(), "quake", "https://x/") is None
    for bad in (None, "", "h1", "0" * 64, H.upper(), H.encode(), 7):
        assert ah.matching_kind(bad, "a  b") is None


def test_a_neutral_key_is_never_a_digest_and_is_accepted_only_for_its_own_text():
    key = ah.neutral_key(TRUE)
    assert len(key) == 62 and re.fullmatch(r"unmatched:[0-9a-f]{52}", key)
    own, other = ah.row_body(TRUE, None), ah.row_body(FALSE, None)
    assert ah.is_own_neutral_key(key, own) and not ah.is_own_neutral_key(key, other)
    assert ah.neutral_key(TRUE.encode()) == key
    second = ah.neutral_keys(own.identity, "claimed:h2")[1]  # the next key is made from the claim, and recomputes with it only
    assert ah.is_own_neutral_key(second, own, "claimed:h2") and not ah.is_own_neutral_key(second, own, "claimed:h3")
    assert ah.claimed_text("x" * 500) != ah.claimed_text("x" * 501)
    assert ah.claimed_text(key, ah.claimed_text("é" * 90)) == ah.claimed_text("é" * 90)  # a kept claim comes back as it was
    assert len(ah.claimed_text("x" * 500)) <= 80 and len(ah.claimed_text("é\n|`<" * 50)) <= 80
    assert not re.search(r"[\n|`<]", ah.claimed_text("a\n| 2 | `<b>"))


# --- a restore ---------------------------------------------------------------------------------------------------------------------


def test_a_forged_hash_from_a_backup_blocks_nothing(tmp_path):
    working, staged = _stores(tmp_path, [], [_art(0, FALSE, H)])
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    stored, multi, _ = _rows(working)[FALSE]
    assert stored == ah.neutral_key(FALSE) and multi == f"claimed:{H}"
    assert counts["_article_hashes"]["unmatched_added"] == 1
    # The genuine text then comes from another backup: before, it was a "duplicate" and was dropped.
    (tmp_path / "2").mkdir()
    _, honest = _stores(tmp_path / "2", [], [_art(1, TRUE)])
    counts, batch = merge_corpus(honest, working, _BATCH_META)
    _ok(working, honest, batch)
    assert counts["articles"]["new"] == 1 and _rows(working)[TRUE][0] == H


def test_a_local_row_restored_by_an_older_version_gives_the_hash_up(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, TRUE)])

    def _kept_alternate(s):
        batch = MergeBatch()
        s.add(batch)
        s.flush()
        s.add(MetadataAlternate(batch_id=batch.id, table_name="article_analyses", local_row_id=1, fields="{}", provenance="{}", origin="unsigned",
                                identity=json.dumps({"article_hash": H, "kind": "summary"})))

    _orm(working, _kept_alternate)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    rows = _rows(working)
    assert rows[TRUE][0] == H and rows[FALSE][:2] == (ah.neutral_key(FALSE), f"claimed:{H}")
    held = counts["_article_hashes"]
    assert held["local_rekeyed"] == 1 and held["rekeyed"] == [{"article_id": rows[FALSE][2], "was": H, "key": rows[FALSE][0]}]
    con = sqlite3.connect(working)
    named = [json.loads(r[0])["article_hash"] for r in con.execute("SELECT identity FROM metadata_alternates")]
    con.close()
    assert named == [rows[FALSE][0]]  # a kept alternate still names its own article
    # Again: nothing is added and nothing changes.
    again, _ = merge_corpus(staged, working, _BATCH_META)
    assert again["articles"]["new"] == 0 and again["_article_hashes"]["local_rekeyed"] == 0 and _rows(working) == rows


def test_children_attach_only_to_the_text_they_were_made_from(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, FALSE, H)])
    _orm(staged, lambda s: s.add(ArticleLink(article_id=1, url="https://l.example/", normalized_url="https://l.example/")))
    merge_corpus(staged, working, _BATCH_META)
    rows = _rows(working)
    con = sqlite3.connect(working)
    owners = [r[0] for r in con.execute("SELECT article_id FROM article_links")]
    con.close()
    assert owners == [rows[FALSE][2]]  # before: the false text's links hung on the true text's article


def test_restoring_the_same_backup_twice_adds_nothing(tmp_path):
    incoming = [_art(0, FALSE, H), _art(1, "same", "h1"), _art(2, "same", "h2"), _art(3, "fine")]
    working, staged = _stores(tmp_path, [], incoming)
    first, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert first["articles"]["new"] == 4
    con = sqlite3.connect(working)
    keys = {r[0] for r in con.execute("SELECT hash FROM articles WHERE content = 'same'")}
    before = con.execute("SELECT * FROM articles ORDER BY id").fetchall()
    con.close()
    assert keys == {ah.neutral_key("same"), ah.neutral_keys(b"same", "claimed:h2")[1]}  # two claims on one text: both kept, told apart
    second, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert second["articles"]["new"] == 0 and second["articles"]["duplicate"] == 4
    # ... and a backup made of the result brings the keys back, accepted because they recompute.
    fresh = tmp_path / "fresh.db"
    _build_corpus(fresh, [], [])
    counts, batch = merge_corpus(working, fresh, _BATCH_META)
    _ok(fresh, working, batch)
    con = sqlite3.connect(fresh)
    assert {r[0] for r in con.execute("SELECT hash FROM articles")} == {r[0] for r in sqlite3.connect(working).execute(
        "SELECT hash FROM articles")}
    con.close()
    con = sqlite3.connect(working)
    assert con.execute("SELECT * FROM articles ORDER BY id").fetchall() == before
    con.close()
    assert _rows(fresh)[FALSE][1] == f"claimed:{H}"  # the first claim is kept, never the key as a claim


def test_a_stolen_neutral_key_is_replaced_and_never_fails_the_check(tmp_path):
    # One row's own key, carried by another row on another text.
    incoming = [_art(0, "victim text", "h1"), _art(1, "thief text", ah.neutral_key("victim text"))]
    working, staged = _stores(tmp_path, [], incoming)
    _, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    rows = _rows(working)
    assert rows["victim text"][0] == ah.neutral_key("victim text") and rows["thief text"][0] == ah.neutral_key("thief text")


@pytest.mark.parametrize("value", [b"\xff\xfe", 12345, "", "x" * 5000, H.upper(), "a\n| 9 | `forged"])
def test_a_value_of_any_shape_is_kept_counted_and_never_refuses(tmp_path, value):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, FALSE)])
    _sql(staged, ("UPDATE articles SET hash = ?", (value,)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["unmatched_added"] == 1
    stored, multi, _ = _rows(working)[FALSE]
    assert stored == ah.neutral_key(FALSE) and multi.startswith("claimed:") and len(multi) <= 80 and "\n" not in multi


def test_honest_rows_of_every_writer_and_a_stand_in_are_untouched(tmp_path):
    from src.database.stand_in import ARTICLE_HASH_PREFIX, ARTICLE_REASON

    u = "hazard://usgs/9"
    mark = f"{ARTICLE_HASH_PREFIX}7)"
    incoming = [_art(0, "scraped  page"), _art(1, "law  text", hashlib.sha256(b"law  text").hexdigest()),
                _art(2, "quake", hashlib.sha256(f"{u}\nquake".encode()).hexdigest(), url=u), _art(3, "", mark),
                _art(4, "a real text", f"{ARTICLE_HASH_PREFIX}8)")]
    working, staged = _stores(tmp_path, [], incoming)
    _sql(staged, ("UPDATE articles SET quarantined = 1, quarantine_reason = ? WHERE hash LIKE ?", (ARTICLE_REASON, "(lost%")))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    rows = _rows(working)
    for a in incoming[:4]:
        assert rows[a["content"]][0] == a["hash"]
    assert rows["a real text"][0] == ah.neutral_key("a real text")  # the mark on a real text is not a stand-in
    assert counts["_article_hashes"]["unmatched_added"] == 1


def test_a_compressed_text_is_judged_on_its_text(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, TRUE), _art(2, FALSE)])
    engine = app_sqlite_engine(staged, future=True)
    with sessionmaker(bind=engine, future=True)() as s:
        for a in s.query(Article).all():
            a.compress_content()
            a.content = ""
        s.commit()
    engine.dispose()
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["duplicate"] == 1 and counts["articles"]["new"] == 1
    assert counts["_article_hashes"]["unmatched_added"] == 0


def test_two_empty_bodies_with_other_compressed_texts_are_not_one_article(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, TRUE)])
    for path in (working, staged):
        engine = app_sqlite_engine(path, future=True)
        with sessionmaker(bind=engine, future=True)() as s:
            for a in s.query(Article).all():
                a.compress_content()
                a.content = ""
            s.commit()
        engine.dispose()
    counts, _ = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["new"] == 1 and counts["_article_hashes"]["local_rekeyed"] == 1


def _pack(path, where, text, *, empty=False):
    from src.utils.compression import database_compressor

    _sql(path, ("UPDATE articles SET compressed_content = ?" + (", content = ''" if empty else "") + " WHERE " + where,
                (text if isinstance(text, bytes) else database_compressor.compress_text_for_storage(text),)))


def test_a_second_text_in_the_compressed_copy_vouches_for_nothing(tmp_path):
    """The app shows the compressed copy and searches ``content``: a true text beside a false one is no proof of either."""
    working, staged = _stores(tmp_path, [], [_art(0, TRUE)])
    _pack(staged, "1", FALSE)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["unmatched_added"] == 1 and _rows(working)[TRUE][1] == f"claimed:{H}"
    (tmp_path / "2").mkdir()
    _, honest = _stores(tmp_path / "2", [], [_art(1, TRUE)])
    counts, batch = merge_corpus(honest, working, _BATCH_META)
    _ok(working, honest, batch)
    assert counts["articles"]["new"] == 1  # before: a duplicate of the row that shows the false text
    assert merge_corpus(staged, working, _BATCH_META)[0]["articles"]["new"] == 0


def _links(path):
    con = sqlite3.connect(path)
    try:
        return sorted(con.execute("SELECT article_id, url FROM article_links"))
    finally:
        con.close()


@pytest.mark.parametrize("hashes", [("h1", None), (None, "h1"), ("h1", "h2"), ("h1", "h2", None)])
@pytest.mark.parametrize("held", [False, True])
def test_two_rows_with_one_text_each_keep_their_own_children(tmp_path, hashes, held):
    working, staged = _stores(tmp_path, [_art(9, "same")] if held else [], [_art(n, "same", h) for n, h in enumerate(hashes)])
    _orm(staged, lambda s: s.add_all([ArticleLink(article_id=n + 1, url=f"https://l.example/{n}", normalized_url=f"https://l.example/{n}")
                                      for n in range(len(hashes))]))
    _, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    links = _links(working)
    assert len(links) == len(hashes) == len({a for a, _ in links})
    for _ in range(2):  # again, and again: each article finds the row it made
        counts, batch = merge_corpus(staged, working, _BATCH_META)
        _ok(working, staged, batch)
        assert counts["articles"]["new"] == 0 and _links(working) == links


@pytest.mark.parametrize("packed", [False, True])
def test_many_rows_with_one_text_are_kept_and_cost_no_more(tmp_path, packed):
    n = 1500
    working, staged = _stores(tmp_path, [], [_art(i, "same text", f"h{i}") for i in range(n)])
    if packed:
        _pack(staged, "1", b"no such format", empty=True)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)  # before: the seventeenth refused the whole restore
    assert counts["articles"]["new"] == n and counts["_article_hashes"]["unmatched_added"] == n
    assert merge_corpus(staged, working, _BATCH_META)[0]["articles"]["duplicate"] == n


def test_the_work_does_not_grow_with_the_square_of_the_rows(tmp_path, monkeypatch):
    calls = []
    real = merge_mod._local_article_row
    monkeypatch.setattr(merge_mod, "_local_article_row", lambda *a: calls.append(1) or real(*a))
    working, staged = _stores(tmp_path, [], [_art(i, "same text", f"h{i}") for i in range(200)])
    for _ in range(2):
        calls.clear()
        merge_corpus(staged, working, _BATCH_META)
        assert len(calls) <= 6 * 200


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_the_order_of_the_rows_decides_nothing(tmp_path, order):
    incoming = [_art(1, FALSE, "h9"), _art(2, TRUE)]
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [incoming[i] for i in order])
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["articles"]["new"] == 1 and counts["articles"]["duplicate"] == 1


@pytest.mark.parametrize("column", ["quarantine_reason", "url", "content_multihash", "compressed_content"])
@pytest.mark.parametrize("hash_", [None, "h1"])
def test_text_that_is_not_utf8_never_stops_a_restore(tmp_path, column, hash_):
    working, staged = _stores(tmp_path, [_art(0, "kept")], [_art(1, FALSE, hash_)])
    _sql(staged, f"UPDATE articles SET {column} = CAST(x'66ff66' AS TEXT)")
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    con = sqlite3.connect(working)
    assert con.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 2
    con.close()
    assert counts["articles"]["new"] == 1
    assert merge_corpus(staged, working, _BATCH_META)[0]["articles"]["new"] == 0


def _loose(path):
    """The backup's ``articles`` without its constraints, as a crafted file may declare it."""
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(articles)") if r[1] != "id"]
    con.close()
    names = ", ".join(cols)
    _sql(path, f"CREATE TABLE a2 (id INTEGER PRIMARY KEY, {names})", f"INSERT INTO a2 (id, {names}) SELECT id, {names} FROM articles",
         "DROP TABLE articles", "ALTER TABLE a2 RENAME TO articles")


def test_a_row_without_a_text_is_left_out_and_attaches_to_nothing(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, TRUE), _art(2, "other"), _art(3, "fine")])
    _orm(staged, lambda s: s.add(ArticleLink(article_id=1, url="https://l.example/", normalized_url="https://l.example/")))
    _loose(staged)
    _sql(staged, "UPDATE articles SET content = NULL, author = 'someone' WHERE id < 3")
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["left_out"] == 2 == counts["articles"]["deferred"] and counts["articles"]["new"] == 1
    con = sqlite3.connect(working)
    assert con.execute("SELECT author FROM articles WHERE hash = ?", (H,)).fetchone()[0] is None  # before: 'someone', and the link
    con.close()
    assert _links(working) == []


def test_one_hash_held_twice_by_a_backup_does_not_refuse_it(tmp_path):
    working, staged = _stores(tmp_path, [], [_art(0, TRUE), _art(1, "other")])
    _loose(staged)
    _sql(staged, ("UPDATE articles SET hash = ?, content = ? WHERE id = 2", (H, TRUE)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["articles"]["new"] == 1 and counts["_article_hashes"]["left_out"] == 1


def _with_a_link(staged):
    _orm(staged, lambda s: s.add(ArticleLink(article_id=1, url="https://l.example/", normalized_url="https://l.example/")))


def test_a_local_text_that_cannot_be_read_keeps_its_hash_and_gets_no_child(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, TRUE)])
    _pack(working, "1", b"damaged", empty=True)
    _with_a_link(staged)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["local_rekeyed"] == 0 and counts["_article_conflicts"]["unclassified"] == 1
    assert counts["_article_hashes"]["left_out"] == 0 and _links(working) == []


def test_a_damaged_copy_beside_a_readable_text_does_not_shield_a_false_one(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, TRUE)])
    _pack(working, "1", b"damaged")
    _with_a_link(staged)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    rows = _rows(working)
    assert rows[TRUE][0] == H and counts["_article_hashes"]["local_rekeyed"] == 1
    assert [a for a, _ in _links(working)] == [rows[TRUE][2]]


def test_the_app_shows_the_readable_text_when_the_copy_is_damaged():
    assert Article(content="kept", compressed_content=b"damaged").get_content() == "kept"
    with pytest.raises(Exception, match="compressed|header"):
        Article(content="", compressed_content=b"damaged").get_content()


def test_two_stores_that_keep_one_text_under_two_claims_do_not_cross_their_children(tmp_path):
    a, first = _stores(tmp_path, [], [_art(1, "same", "h1"), _art(2, "same", "h2")])
    (tmp_path / "2").mkdir()
    b, second = _stores(tmp_path / "2", [], [_art(2, "same", "h2"), _art(1, "same", "h1")])
    for staged, names in ((first, ("h1", "h2")), (second, ("h2", "h1"))):
        _orm(staged, lambda s, names=names: s.add_all(
            [ArticleLink(article_id=n + 1, url=f"https://l.example/{h}", normalized_url=f"https://l.example/{h}") for n, h in enumerate(names)]))
    merge_corpus(first, a, _BATCH_META)
    merge_corpus(second, b, _BATCH_META)
    before = _links(a)
    counts, batch = merge_corpus(b, a, _BATCH_META)
    _ok(a, b, batch)
    assert counts["articles"]["new"] == 0 and _links(a) == before


def test_a_copy_that_says_it_is_huge_is_not_unpacked(monkeypatch):
    from src.utils import compression

    packed = compression.database_compressor.compress_text_for_storage("ab " * 100)
    assert ah.row_body("", packed).readable
    monkeypatch.setattr(ah, "_MAX_NORMALISED", 299)
    monkeypatch.setattr(type(compression.database_compressor), "decompress_text_from_storage", lambda *a: pytest.fail("unpacked"))
    assert not ah.row_body("", packed).readable


def test_a_copy_that_packs_as_no_text_does_is_not_unpacked(monkeypatch):
    """A backup of a few megabytes must not be able to make an import unpack gigabytes: the work is held in proportion to it."""
    from src.utils.compression import MAX_DECOMPRESSED_BYTES, database_compressor

    pack = database_compressor.compress_text_for_storage
    small, bomb = pack("ab " * 20_000), pack("ab " * 2_000_000)
    assert ah._MAX_RATIO * len(bomb) < 6_000_000 < MAX_DECOMPRESSED_BYTES
    assert ah.row_body("", small).readable  # up to 64 KB, whatever the proportion
    ordinary = " ".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(20_000))
    assert ah.row_body(ordinary, pack(ordinary)) == ah.Body(ordinary, ordinary.encode())
    monkeypatch.setattr(type(database_compressor), "decompress_text_from_storage", lambda *a: pytest.fail("unpacked"))
    assert not ah.row_body("", bomb).readable
    beside = ah.row_body("a text", bomb)
    assert beside.readable and not beside.whole


EVENT = "hazard://usgs/1"
EVENT_HASH = hashlib.sha256(f"{EVENT}\nquake".encode()).hexdigest()
QUOTED = f"{EVENT}\nquake"  # another text, whose own raw hash is the event's


def test_a_text_that_begins_with_an_events_address_keeps_its_own_hash_true():
    assert ah.matching_kind(EVENT_HASH, "quake", EVENT) == "url+content"
    assert ah.matching_kind(EVENT_HASH, QUOTED, "https://x.example/") == "raw" and ah.hash_note(EVENT_HASH, QUOTED) is None
    assert ah.reads_as_hazard(ah.row_body(QUOTED, None)) and ah.reads_as_hazard(ah.row_body(QUOTED.upper(), None))
    assert not any(ah.reads_as_hazard(ah.row_body(t, None)) for t in ("quake", EVENT, f"Said {EVENT}\nquake"))
    # The address cannot take a line of the text for its own.
    long = hashlib.sha256(f"{EVENT}\nquake\nmore".encode()).hexdigest()
    assert ah.matching_kind(long, "more", f"{EVENT}\nquake") is None and ah.matching_kind(long, "quake\nmore", EVENT) == "url+content"


@pytest.mark.parametrize("event_is_here", [True, False])
def test_a_restore_never_takes_that_text_for_the_event(tmp_path, event_is_here):
    event, quoted = _art(0, "quake", EVENT_HASH, url=EVENT), _art(1, QUOTED, EVENT_HASH)
    working, staged = _stores(tmp_path, *([[event], [quoted]] if event_is_here else [[quoted], [event]]))
    for again in (False, True):
        counts, batch = merge_corpus(staged, working, _BATCH_META)
        _ok(working, staged, batch)
        assert counts["articles"]["new"] == (0 if again else 1)
        rows = _rows(working)
        assert len(rows) == 2 and rows["quake"][0] == EVENT_HASH and rows[QUOTED][0] == ah.neutral_key(QUOTED)


def test_a_new_event_takes_its_hash_back_and_another_writer_finds_its_own_text(tmp_path):
    from src.ingest.held_text import held_article_id, release_hash

    path = tmp_path / "live.db"
    _build_corpus(path, [{"domain": "s.example"}], [_art(0, QUOTED, EVENT_HASH)])

    def work(s):
        assert not release_hash(s, EVENT_HASH) and held_article_id(s, EVENT_HASH) == 1  # the same text again: already held
        assert release_hash(s, EVENT_HASH, hazard=True)

    _orm(path, work)
    assert _rows(path)[QUOTED][0] == ah.neutral_key(QUOTED)
    assert "release_hash(session, content_hash, hazard=True)" in (REPO / "src/hazards/ingest.py").read_text(encoding="utf-8")


def test_an_event_whose_own_text_begins_so_keeps_its_hash(tmp_path):
    from src.ingest.held_text import release_hash

    path, text = tmp_path / "live.db", "hazard://quoted/by the title\nmagnitude 5"
    own = hashlib.sha256(f"{EVENT}\n{text}".encode()).hexdigest()
    _build_corpus(path, [{"domain": "s.example"}], [_art(0, text, own, url=EVENT)])
    _orm(path, lambda s: pytest.fail("given up") if release_hash(s, own, hazard=True) else None)


@pytest.mark.parametrize("by_fetch", [True, False])
def test_a_store_that_holds_every_key_of_a_text_cannot_keep_the_hash(tmp_path, by_fetch):
    """A crafted backup can take in advance the keys made from a text and a claim, never one drawn when it is needed."""
    from src.ingest.held_text import release_hash

    keys = ah.neutral_keys(QUOTED.encode(), f"claimed:{EVENT_HASH}")
    local = [_art(0, QUOTED, EVENT_HASH), *(_art(n + 1, f"filler {n}", k) for n, k in enumerate(keys))]
    working, staged = _stores(tmp_path, local, [_art(99, "quake", EVENT_HASH, url=EVENT)])
    if by_fetch:
        _orm(working, lambda s: None if release_hash(s, EVENT_HASH, hazard=True) else pytest.fail("kept"))
    else:
        counts, batch = merge_corpus(staged, working, _BATCH_META)
        _ok(working, staged, batch)
        assert counts["articles"]["new"] == 1 and _rows(working)["quake"][0] == EVENT_HASH
    key = _rows(working)[QUOTED][0]
    assert ah.is_unmatched(key) and key not in keys


def test_two_texts_that_cannot_be_compared_are_not_one(tmp_path, monkeypatch):
    working, staged = _stores(tmp_path, [_art(0, "quake", EVENT_HASH, url=EVENT)], [_art(1, QUOTED, EVENT_HASH)])
    monkeypatch.setattr(ah, "_MAX_NORMALISED", 1)
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["new"] == 1 and len(_rows(working)) == 2


def test_the_page_says_not_checked_when_that_is_what_is_known(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.database.session import get_db
    from src.utils.compression import database_compressor

    text = "ab " * 200_000
    path = tmp_path / "live.db"
    _build_corpus(path, [{"domain": "s.example"}], [_art(0, FALSE, H), _art(1, "x", ah.text_hash(text)), _art(2, "honest text")])
    _sql(path, ("UPDATE articles SET content = '', compressed_content = ? WHERE hash = ?",
                (database_compressor.compress_text_for_storage(text), ah.text_hash(text))))
    engine = app_sqlite_engine(path, future=True, connect_args={"check_same_thread": False})

    def _db():
        with sessionmaker(bind=engine, future=True)() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    try:
        with TestClient(app) as client:
            pages = [client.get(f"/api/articles/{i}/view").text for i in (1, 2, 3)]
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
    said = [["could not be checked against the text shown here" in p, "is not a hash of this stored text" in p] for p in pages]
    assert said == [[False, True], [True, False], [False, False]]


def test_a_layout_difference_of_such_a_text_is_still_one_article(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, QUOTED)], [_art(1, QUOTED + "\n")])
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["articles"]["new"] == 0 and len(_rows(working)) == 1


def test_the_carry_step_unpacks_no_more_than_the_check(monkeypatch):
    from src.utils.compression import database_compressor

    pack = database_compressor.compress_text_for_storage
    assert merge_mod._stored_text("", pack("a text")) == "a text" and merge_mod._stored_text(None, None) == ""
    assert merge_mod._stored_text("a text", b"not a copy") == "a text"  # as the app shows it
    assert merge_mod._stored_text("one", pack("two")) is None and merge_mod._stored_text("", b"not a copy") is None
    bomb = pack("ab " * 2_000_000)
    monkeypatch.setattr(type(database_compressor), "decompress_text_from_storage", lambda *a: pytest.fail("unpacked"))
    assert merge_mod._stored_text("", bomb) is None


BIG = 65 * 1024 * 1024  # past what the check unpacks, within what the app shows


def test_a_false_text_in_a_copy_too_large_to_check_takes_no_hash(tmp_path):
    """The app unpacks a copy of up to 256 MB, so one the check does not unpack must never pass as the readable text."""
    from src.utils.compression import MAX_DECOMPRESSED_BYTES, database_compressor

    assert ah._MAX_NORMALISED < BIG < MAX_DECOMPRESSED_BYTES
    working, staged = _stores(tmp_path, [], [_art(1, TRUE)])
    _sql(staged, ("UPDATE articles SET compressed_content = ?", (database_compressor.compress_text_for_storage(FALSE + "\n" * BIG),)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["unmatched_added"] == 1
    (tmp_path / "2").mkdir()
    _, honest = _stores(tmp_path / "2", [], [_art(1, TRUE)])
    counts, batch = merge_corpus(honest, working, _BATCH_META)
    _ok(working, honest, batch)
    assert counts["articles"]["new"] == 1


def test_only_an_equal_large_copy_is_the_same_text(monkeypatch):
    from src.utils.compression import database_compressor

    monkeypatch.setattr(ah, "_MAX_NORMALISED", 99)
    pack = database_compressor.compress_text_for_storage
    text = "ab " * 100
    assert ah.judge(ah.text_hash(text), ah.row_body(text, pack(text))) == "good"
    for other in ("ba " * 100, "ab " * 90):  # the same length, and another one
        body = ah.row_body(text, pack(other))
        assert body.readable and not body.whole and ah.judge(ah.text_hash(text), body) == "bad"
        assert ah.hash_note(ah.text_hash(text), text, pack(other)) == ah.TWO_TEXTS_NOTE


def test_a_backup_that_repeats_a_hash_already_here_attaches_one_of_them(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, TRUE), _art(2, "x")])
    _orm(staged, lambda s: s.add_all([ArticleLink(article_id=n, url="https://l.example/", normalized_url="https://l.example/") for n in (1, 2)]))
    _loose(staged)
    _sql(staged, ("UPDATE articles SET hash = ?, content = ? WHERE id = 2", (H, TRUE)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["articles"]["duplicate"] == 1 == counts["_article_hashes"]["left_out"] and len(_links(working)) == 1


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_copy_and_a_layout_variant_of_one_article_here_do_not_both_attach(tmp_path, order):
    texts = (TRUE, TRUE.replace(" ", "\n", 1))
    assert generate_content_hash(texts[0]) == generate_content_hash(texts[1]) and texts[0] != texts[1]
    h = generate_content_hash(TRUE)
    working, staged = _stores(tmp_path, [_art(0, TRUE, h)], [_art(1, "x"), _art(2, "y")])
    _orm(staged, lambda s: s.add_all([ArticleLink(article_id=n, url=f"https://l.example/{n}", normalized_url=f"https://l.example/{n}") for n in (1, 2)]))
    _loose(staged)
    _sql(staged, *(("UPDATE articles SET hash = ?, content = ? WHERE id = ?", (h, texts[k], n)) for n, k in enumerate(order, 1)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["left_out"] == 1 and len(_links(working)) == 1


@pytest.mark.parametrize("order", [(TRUE, FALSE), (FALSE, TRUE)])
def test_a_row_rekeyed_here_still_pairs_with_its_own_copy_in_the_backup(tmp_path, order):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, "x"), _art(2, "y")])
    _orm(staged, lambda s: s.add_all([ArticleLink(article_id=n, url=f"https://l.example/{n}", normalized_url=f"https://l.example/{n}") for n in (1, 2)]))
    _loose(staged)
    _sql(staged, *(("UPDATE articles SET hash = ?, content = ? WHERE id = ?", (H, t, n)) for n, t in enumerate(order, 1)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["_article_hashes"]["left_out"] == 0 and len(_links(working)) == 2


def test_a_repeated_good_hash_against_a_bad_local_row(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, FALSE, "h1"), _art(2, TRUE), _art(3, TRUE, "h3")])
    _loose(staged)
    _sql(staged, ("UPDATE articles SET hash = ?", (H,)), ("UPDATE articles SET content = NULL, compressed_content = NULL WHERE id = 99",))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    rows = _rows(working)
    assert rows[TRUE][0] == H and rows[FALSE][0] == ah.neutral_key(FALSE) and len(rows) == 2
    assert counts["_article_hashes"]["left_out"] == 1


def test_a_text_held_only_in_the_compressed_copy_passes_the_check(tmp_path):
    working, staged = _stores(tmp_path, [], [_art(0, TRUE), _art(1, "x")])
    _loose(staged)
    _pack(staged, "id = 1", TRUE)
    _sql(staged, "UPDATE articles SET content = NULL WHERE id = 1", ("UPDATE articles SET hash = ? WHERE id = 2", (H,)))
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    _ok(working, staged, batch)
    assert counts["articles"]["new"] == 2


def test_an_unchecked_claim_never_moves_to_another_row(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, TRUE)], [_art(1, TRUE, "h1")])
    _sql(working, "UPDATE articles SET content_multihash = NULL")
    _sql(staged, "UPDATE articles SET content_multihash = 'claimed:zzz'")
    counts, _ = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["duplicate"] == 1 and _rows(working)[TRUE][1] is None


def test_an_article_whose_source_is_missing_is_not_counted_as_added(tmp_path):
    working, staged = _stores(tmp_path, [], [_art(0, FALSE, "h1"), _art(1, "x", "h2")])
    _sql(staged, "PRAGMA foreign_keys = OFF", "UPDATE articles SET source_id = 99 WHERE id = 1")
    counts, _ = merge_corpus(staged, working, _BATCH_META)
    assert counts["articles"]["new"] == 1 == counts["_article_hashes"]["unmatched_added"]


def test_a_huge_text_is_hashed_in_slices_with_the_same_result(monkeypatch):
    monkeypatch.setattr(ah, "_SLICE", 7)
    for t in ("", " ", "a", " a  b\u2003c\x1cd " * 9, "x" * 50, "x" * 50 + "  y", "  " * 30 + "z"):
        if t:
            assert ah._normalised_digest(t) == generate_content_hash(t), repr(t)


def test_a_part_does_not_take_an_article_stored_here_since(tmp_path):
    from src.backup.part_import import _pair_with_main

    working, staged = _stores(tmp_path, [_art(0, TRUE), _art(1, "held", generate_content_hash("new"))], [_art(2, TRUE), _art(3, "new"), _art(4, "z")])
    con = sqlite3.connect(working)
    con.execute("ATTACH ? AS inc", (str(staged),))
    _pair_with_main(con, [1, 2, 3])
    assert con.execute("SELECT old, new FROM temp.article_twin").fetchall() == [(1, 1)]  # the second hash is held by another text
    con.close()


def test_the_backup_is_never_written(tmp_path):
    working, staged = _stores(tmp_path, [_art(0, FALSE, H)], [_art(1, TRUE), _art(2, "x", "h1")])
    before = hashlib.sha256(staged.read_bytes()).hexdigest()
    merge_corpus(staged, working, _BATCH_META)
    assert hashlib.sha256(staged.read_bytes()).hexdigest() == before


# --- a fetch and custody -----------------------------------------------------------------------------------------------------------


@pytest.fixture()
def bad_store(tmp_path):
    path = tmp_path / "live.db"
    _build_corpus(path, [{"domain": "s.example"}], [_art(0, FALSE, H), _art(1, "honest text")])
    engine = app_sqlite_engine(path, future=True)
    with sessionmaker(bind=engine, future=True)() as s:
        yield s
    engine.dispose()


def test_a_held_hash_counts_only_with_its_own_text(bad_store):
    from src.ingest import dedup_front
    from src.ingest.held_text import held_article_id, release_hash
    from src.ingest.pipeline import _exists

    dedup_front._reset_for_tests()
    s = bad_store
    assert not _exists(s, hash=H) and H not in dedup_front.seen_content_hash()  # before: "already stored"
    assert _exists(s, hash=generate_content_hash("honest text"))
    assert not release_hash(s, generate_content_hash("honest text")) and not release_hash(s, "0" * 64)
    assert release_hash(s, H)
    s.rollback()
    assert held_article_id(s, H) is None and s.query(Article).filter_by(hash=H).one().content == FALSE  # rolled back whole
    assert release_hash(s, H)
    s.add(Article(url="https://s.example/n", canonical_url="https://s.example/n", source_id=s.query(Source).first().id,
                  title="n", content=TRUE, hash=H))
    s.commit()
    assert s.get(Article, held_article_id(s, H)).content == TRUE
    old = s.query(Article).filter_by(content=FALSE).one()
    assert old.hash == ah.neutral_key(FALSE) and old.content_multihash == f"claimed:{H}" and old.updated_at is None


def test_a_held_text_that_is_not_utf8_is_no_error_for_a_fetch(bad_store):
    from sqlalchemy import text

    from src.ingest.held_text import held_article_id, release_hash

    bad_store.execute(text("UPDATE articles SET content = CAST(x'66ff66' AS TEXT) WHERE id = 1"))
    bad_store.commit()
    assert held_article_id(bad_store, H) is None and release_hash(bad_store, H)  # before: an error that ended the whole import


def test_every_writer_frees_the_hash_before_it_stores():
    """In each function that stores an article (``session.add``, or a hash set on a row), the hash is freed on an earlier line."""
    for name in ("ingest/pipeline.py", "ingest/batch.py", "ingest/email.py", "ingest/pdf_import.py", "ingest/ipcc_spm.py",
                 "wiki/corpus.py", "law/corpus.py", "hazards/ingest.py", "stats/series_corpus.py"):
        tree = ast.parse((REPO / "src" / name).read_text(encoding="utf-8"))
        checked = 0
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            stores, frees = [], []
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "add" and n.args \
                        and getattr(n.args[0], "id", "") in ("a", "art", "article") and "ession" in ast.dump(n.func.value) or isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Attribute) and n.targets[0].attr == "hash":
                    stores.append(n.lineno)
                elif isinstance(n, ast.Call) and getattr(n.func, "id", "") == "release_hash":
                    frees.append(n.lineno)
            if stores:
                checked += 1
                assert frees and min(frees) < min(stores), (name, fn.name)
        assert checked, name


def test_a_law_page_whose_row_holds_a_false_text_under_its_hash_is_healed(bad_store):
    from src.stats.series_corpus import render_series, series_canonical_url, upsert_series_article

    s = bad_store
    args = {"agency": "A", "series_id": "S", "ref_area": "FR"}
    _, body = render_series(**args, points=[("2020", 1.0)])
    url = series_canonical_url("A", "S", "FR")
    s.add(Article(url=url, canonical_url=url, source_id=1, title="x", content="a false table",
                  hash=hashlib.sha256(body.encode()).hexdigest()))
    s.commit()
    out = upsert_series_article(s, **args, points=[("2020", 1.0)])
    assert out["status"] == "updated"  # before: "unchanged", and the false table stayed
    healed = s.query(Article).filter_by(url=url).one()
    assert healed.content == body and healed.content_multihash == f"sha2-256:{healed.hash}"  # no claim is left on a good hash


def test_a_late_custody_entry_signs_the_hash_of_the_text(bad_store):
    from contextlib import nullcontext

    from src.custody.pending import _columns_for

    ids = [a.id for a in bad_store.query(Article).order_by(Article.id)]
    cols = _columns_for(ids, session_factory=lambda: nullcontext(bad_store))
    assert cols[ids[0]]["item_hash"] == hashlib.sha256(FALSE.encode()).hexdigest() and cols[ids[0]]["stored_hash"] == H
    assert cols[ids[0]]["stored_hash_note"] == ah.MISMATCH_NOTE
    assert cols[ids[1]]["item_hash"] == generate_content_hash("honest text") and "stored_hash_note" not in cols[ids[1]]


@pytest.mark.parametrize("kept", [True, False])
def test_a_rekeying_is_written_to_the_custody_log_only_where_one_is_kept(bad_store, tmp_path, monkeypatch, kept):
    from src.custody import rekeys

    seen = []

    class Log:
        def __init__(self, anchoring_mode=None):
            assert anchoring_mode == "local"  # never an outside timestamp: no consent covers this entry

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def record(self, item_id, item_hash, action, **kw):
            seen.append((item_id, item_hash, action.value, kw["metadata"]))

    monkeypatch.setattr("src.custody.log.CustodyLog", Log)
    monkeypatch.setattr(rekeys, "_kept", lambda: type("P", (), {"default_actor": None})() if kept else None)
    from src.ingest.held_text import release_hash

    release_hash(bad_store, H)
    bad_store.rollback()
    release_hash(bad_store, H)
    assert not seen  # nothing before the commit, and nothing for the rolled-back one
    bad_store.commit()
    assert [x[:3] for x in seen] == ([("article:1", hashlib.sha256(FALSE.encode()).hexdigest(), "annotate")] if kept else [])
    if kept:
        assert seen[0][3]["was"] == H and seen[0][3]["key"] == ah.neutral_key(FALSE)


@pytest.fixture()
def logged(monkeypatch):
    rows = []
    monkeypatch.setattr("src.custody.rekeys.record_articles", lambda r: rows.extend(r))
    return rows


def test_a_savepoint_neither_signs_a_rekeying_early_nor_hides_it(bad_store, logged):
    """The collector's batch indexes inside savepoints, and SQLAlchemy calls the end of one a commit or a rollback too."""
    from src.ingest.held_text import release_hash

    s = bad_store
    assert release_hash(s, H)
    with s.begin_nested():
        pass
    s.begin_nested().rollback()
    assert not logged  # nothing before the outer commit
    s.rollback()
    assert not logged  # and nothing at all when it never comes
    inner = s.begin_nested()
    assert release_hash(s, H)
    inner.rollback()
    s.commit()
    assert not logged and s.get(Article, 1).hash == H
    assert release_hash(s, H)
    s.begin_nested().rollback()
    s.commit()
    assert [r[0] for r in logged] == [1]


def test_a_rekeying_undone_and_repeated_is_signed_once(bad_store, logged):
    from src.ingest.held_text import release_hash

    inner = bad_store.begin_nested()
    assert release_hash(bad_store, H)
    inner.rollback()
    assert release_hash(bad_store, H)
    bad_store.commit()
    assert len(logged) == 1


def test_a_row_healed_by_another_writer_meanwhile_keeps_its_hash(bad_store, logged, monkeypatch):
    from src.ingest import held_text

    def _healed_first(session):
        art = session.get(Article, 1)
        art.content = TRUE
        session.flush()

    monkeypatch.setattr(held_text, "hold_write_window", _healed_first)
    assert not held_text.release_hash(bad_store, H)
    bad_store.commit()
    assert not logged and bad_store.get(Article, 1).hash == H


def test_a_recheck_that_changes_nothing_keeps_no_other_writer_waiting(bad_store, monkeypatch):
    from src.database import writer
    from src.ingest import held_text

    calls, had = [], []
    monkeypatch.setattr(held_text, "holds_write_window", lambda s: had[-1])
    monkeypatch.setattr(held_text, "release_if_held", lambda s: calls.append(1))
    monkeypatch.setattr(held_text, "_held", lambda s, h, seen=[]: (seen.append(1), (1, None, "bad") if len(seen) % 2 else None)[1])
    for already, expected in ((False, 1), (True, 1)):  # released only when this call took it
        had.append(already)
        assert not held_text.release_hash(bad_store, H) and len(calls) == expected
    assert not writer.holds_write_window(bad_store)


def test_a_row_healed_in_the_same_transaction_is_not_signed_as_rekeyed(bad_store, logged):
    from src.ingest.held_text import release_hash

    assert release_hash(bad_store, H)
    art = bad_store.get(Article, 1)
    art.content, art.hash = TRUE, H
    bad_store.commit()
    assert not logged


def test_a_restore_signs_one_entry_for_all_it_rekeyed(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from src.custody import rekeys

    working, staged = _stores(tmp_path, [_art(0, FALSE, H), _art(1, "b", generate_content_hash("c"))], [_art(2, TRUE), _art(3, "c")])
    counts, batch = merge_corpus(staged, working, _BATCH_META)
    held = counts["_article_hashes"]
    rows = [(r["article_id"], r["was"], r["key"]) for r in held["rekeyed"]]
    assert held["local_rekeyed"] == 2 and held["rekeyed_digest"] == hashlib.sha256(
        json.dumps([list(r) for r in rows], separators=(",", ":")).encode()).hexdigest()
    seen = []
    monkeypatch.setattr(rekeys, "_record", lambda e: seen.extend(e) or len(e))
    engine = app_sqlite_engine(working, future=True)
    with sessionmaker(bind=engine, future=True)() as s:
        s.get(MergeBatch, batch).report_json = json.dumps({"article_hashes": held})
        s.commit()
        monkeypatch.setattr("src.database.session.session_scope", lambda: nullcontext(s))
        assert rekeys.record_restore([batch, batch + 1]) == 1
    engine.dispose()
    assert seen[0][:2] == (f"restore:{batch}", held["rekeyed_digest"]) and seen[0][2]["count"] == 2


def test_the_real_custody_log_takes_the_entry(tmp_path, monkeypatch):
    from src.custody import rekeys
    from src.custody.log import CustodyLog

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rekeys, "_kept", lambda: type("P", (), {"default_actor": None})())
    assert rekeys.record_articles([(1, ah.text_hash(FALSE), H, ah.neutral_key(FALSE))]) == 1
    with CustodyLog(create=False) as log:
        assert log.verify() == (True, [])


def test_a_late_entry_for_a_hash_stored_as_bytes_can_be_written(bad_store):
    from contextlib import nullcontext

    from sqlalchemy import text

    from src.custody.pending import _columns_for

    bad_store.execute(text("UPDATE articles SET hash = x'ff00' WHERE id = 1"))
    cols = _columns_for([1], session_factory=lambda: nullcontext(bad_store))
    json.dumps(cols[1])  # what is signed is JSON
    bad_store.execute(text("UPDATE articles SET content = CAST(x'66ff66' AS TEXT) WHERE id = 1"))
    both = _columns_for([1, 2], session_factory=lambda: nullcontext(bad_store))
    assert both[1]["item_hash"] == hashlib.sha256(b"f\xfff").hexdigest() and "stored_hash_note" not in both[2]


# --- where the value is shown ------------------------------------------------------------------------------------------------------


def test_the_surfaces_say_when_the_value_is_not_the_texts(bad_store):
    from src.analytics.claim_bundle import _article_record
    from src.api.main import _article_row
    from src.reporting.evidence import build_manifest
    from src.verification.fixity import audit_fixity

    false, honest = bad_store.query(Article).order_by(Article.id).all()
    assert _article_row(false)["hash_note"] == ah.MISMATCH_NOTE and "hash_note" not in _article_row(honest)
    assert "stored_hash_note" in _article_record(false, None, full_text=False)
    assert "stored_hash_note" not in _article_record(honest, None, full_text=False)
    assert build_manifest([false, honest], case_name=None)["stored_hash_not_of_the_text"]["ids"] == [false.id]
    assert "stored_hash_not_of_the_text" not in build_manifest([honest], case_name=None)
    from src.ingest.held_text import release_hash

    release_hash(bad_store, H)
    bad_store.commit()
    assert _article_row(false)["hash_note"] == ah.UNMATCHED_NOTE
    out = audit_fixity(bad_store)
    assert build_manifest([false], case_name=None)["items"][0]["content_sha256"] == hashlib.sha256(FALSE.encode()).hexdigest()
    assert out["mismatched"] == 1 and out["mismatches"][0]["claimed_hash_unchecked"] == H


def test_fixity_and_the_surfaces_judge_both_copies_of_a_text(bad_store):
    from src.reporting.evidence import build_manifest
    from src.utils.compression import database_compressor
    from src.verification.fixity import audit_fixity

    first, second = bad_store.query(Article).order_by(Article.id).all()
    second.compressed_content = database_compressor.compress_text_for_storage(FALSE)  # shown, beside an honest ``content``
    first.url, first.content, first.hash = "https://w.example/", "t", hashlib.sha256(b"https://w.example/\nt").hexdigest()
    bad_store.commit()
    out = audit_fixity(bad_store)
    assert out["mismatched"] == 2 and "two different texts" in out["mismatches"][1]["reason"]  # a web row never hashes with its address
    assert ah.article_hash_note(second) == ah.TWO_TEXTS_NOTE
    second.content, second.hash = "", H
    second.compressed_content = database_compressor.compress_text_for_storage(TRUE)
    bad_store.commit()
    assert ah.article_hash_note(second) is None and audit_fixity(bad_store)["mismatched"] == 1
    assert build_manifest([second], case_name=None)["items"][0]["content_sha256"] == hashlib.sha256(TRUE.encode()).hexdigest()


def test_a_text_that_cannot_be_read_is_never_signed_as_checked(bad_store):
    from contextlib import nullcontext

    from src.custody.pending import _columns_for
    from src.reporting.evidence import build_manifest

    art = bad_store.get(Article, 1)
    art.content, art.compressed_content = "", b"damaged"
    bad_store.commit()
    cols = _columns_for([1], session_factory=lambda: nullcontext(bad_store))[1]
    assert cols["item_hash"] == H and cols["item_hash_is"] == "the recorded value, not checked"
    manifest = build_manifest([art], case_name=None)
    assert manifest["text_not_readable_here"]["ids"] == [1] and "stored_hash_not_of_the_text" not in manifest


def test_the_restore_report_says_it_in_words():
    from src.backup.import_reports import render_import_report_markdown as render_markdown

    text = render_markdown({"plan": {"_article_hashes": {"unmatched_added": 3, "unmatched_already_held": 1, "local_rekeyed": 2,
                                                         "rekeyed": [{"article_id": 5, "was": H, "key": ah.neutral_key(FALSE)}]}}})
    assert "recorded hash is not a hash of their text" in text and ah.neutral_key(FALSE) in text
    assert "recorded hash" not in render_markdown({"plan": {"_article_hashes": {"unmatched_added": 0, "local_rekeyed": 0}}})
    only_local = render_markdown({"plan": {"_article_hashes": {"unmatched_added": 0, "local_rekeyed": 1, "left_out": 2}}})
    assert "were added under a neutral key" not in only_local and "2 articles of the backup were left out" in only_local


# --- no new reader that believes the bare column --------------------------------------------------------------------------------------

#: Every module that reads ``Article.hash`` as a column, and why it may. A new one is added here only with its own reason.
_READERS = {
    "src/analytics/claim_bundle.py": "shows it with the note",
    "src/api/main.py": "shows it with the note",
    "src/backup/merge.py": "none in the ORM; the SQL is below",
    "src/briefing/card_audit.py": "shows it with the note",
    "src/bulletin/evidence.py": "shows it with the note",
    "src/custody/pending.py": "signs the recomputed hash",
    "src/database/stand_in.py": "a range over the stand-in mark",
    "src/api/integrity.py": "names it in a description only",
    "src/hazards/ingest.py": "after release_hash", "src/ingest/email.py": "after held_article_id",
    "src/ingest/held_text.py": "the check itself", "src/ingest/ipcc_spm.py": "after release_hash",
    "src/ingest/pdf_import.py": "after release_hash", "src/law/corpus.py": "after release_hash",
    "src/reporting/evidence.py": "says it in the manifest", "src/reporting/methods.py": "lane F3's part of row 1313",
    "src/scheduler/runlog.py": "shows it with the note", "src/verification/fixity.py": "the audit of the column",
    "src/analytics/golden_output.py": "a label for a test comparison", "src/backup/artifact.py": "a digest over the rows as stored",
    "src/backup/stream_backup.py": "a digest over the rows as stored",
    "src/wiki/corpus.py": "after release_hash", "src/stats/series_corpus.py": "after release_hash",
}


def test_no_other_module_reads_the_article_hash():
    rx = re.compile(r"\bArticle\.hash\b|filter_by\(hash=|\b(?:a|art|article|r|row)\.hash\b|(?i:select\b.*\bhash\b.*\bfrom (?:\w+\.)?articles\b)")
    found = {str(p.relative_to(REPO)) for p in (REPO / "src").rglob("*.py")
             if any(rx.search(line.split("#")[0]) for line in p.read_text(encoding="utf-8").splitlines())}
    known = set(_READERS) | {"src/backup/part_import.py", "src/backup/alternates.py", "src/ingest/pipeline.py",
                             "src/monitoring/merge_diag.py", "src/utils/article_hash.py", "src/ingest/batch.py", "src/database/models.py"}
    assert found <= known, f"a new reader of articles.hash: check it with src/utils/article_hash.py, then list it: {found - known}"


def test_the_merge_joins_articles_on_the_hash_only_in_the_identity_step_and_the_check():
    src = Path(merge_mod.__file__).read_text(encoding="utf-8")
    joins = [ln.strip() for ln in src.splitlines() if re.search(r"\b\w\.hash = i\.hash|i\.hash = \w\.hash", ln) and ln.strip().startswith('"')]
    assert len(joins) == 2, joins  # _plan_article_identity's one pass, and verify_merge's sample


def test_a_list_or_an_export_unpacks_nothing(bad_store, monkeypatch, tmp_path):
    """A crafted few kilobytes can unpack to many megabytes, so a list says the value was not checked there."""
    from datetime import datetime

    from src.api.main import _article_row
    from src.scheduler.runlog import export_delta
    from src.utils.compression import database_compressor

    false, honest = bad_store.query(Article).order_by(Article.id).all()
    honest.compressed_content = database_compressor.compress_text_for_storage("honest text")
    honest.content = ""
    bad_store.commit()
    assert ah.article_hash_note(honest) is None
    monkeypatch.setattr(type(database_compressor), "decompress_text_from_storage", lambda *a: pytest.fail("unpacked"))
    assert _article_row(honest)["hash_note"] == ah.COPY_NOTE and _article_row(false)["hash_note"] == ah.MISMATCH_NOTE
    out = json.loads(Path(export_delta(bad_store, started_at=datetime(2000, 1, 1), export_dir=str(tmp_path / "d"))).read_text(encoding="utf-8"))
    assert {a["id"]: a["hash_note"] for a in out["data"]} == {
        false.id: ah.MISMATCH_NOTE, honest.id: ah.COPY_NOTE}
    source = (REPO / "src/api/main.py").read_text(encoding="utf-8")
    assert source.count("article_hash_note(a)") == 1 and source.count("listed_hash_note(a)") == 3  # the one article's own page
    honest.hash = ah.neutral_key(TRUE)
    assert ah.listed_hash_note(honest) == ah.UNMATCHED_NOTE
