"""The source-quality export streams its zip: bounded memory, nothing on a drive, a clean stop (row 786).

Field observation behind it: the export was running when machines of 1 to 2.5 GB were killed for memory (process
memory up about 1 GB in 14 minutes; the attribution to this job is inferred). On a synthetic plaintext store the
old code held about 3 KB of Python objects for every article of the corpus (tracemalloc peak 65.9 MB at 20,000
articles and 181.1 MB at 60,000), then every member as bytes, the zip, and a copy of the zip.

What is pinned here:

* NOTHING ON A DRIVE. The export reads decrypted article text and keyword data; none of it may exist as a file
  of this app's making, in the diagnostics folder, the temp folder or anywhere a Python ``open`` reaches.
* MEMORY. ``tracemalloc`` peaks of the whole route INCLUDING the response (the stream is consumed piece by piece,
  never joined) at N and 3N articles: under a stated bound, and the growth per added article far under what the
  old code held. It still grows a little (flat arrays for exact percentiles and seeded picks, and bookkeeping per
  source), which the bound allows for and the module text states. tracemalloc sees Python's allocations only, not
  SQLite's page cache or sorter: the process figures are in the ledger row.
* SAME OUTPUT. Every member has the bytes the code before row 786 produced on the same store (pinned digests),
  equals what the list-form functions give, and the route's zip holds the same members.
* THE CLEAN STOP. When the memory check refuses, or the work raises, the zip is still finished and opens; its
  manifest, the last member, says so and names what is complete, what was cut short (a prefix ending on a whole
  line) and what is absent, and the archive comment marks it. Through the app's real middleware too, where an
  exception after the first bytes would otherwise reach the browser as a clean 200 and half a zip. The Field data
  button reads the zip's end before saving it (run in node).
* THE READER GONE. A disconnect stops the corpus reads at the next page and the session is closed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import asyncio
import builtins
import gc
import hashlib
import io
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.orm import Session

from src.analytics import keyword_log_export as kle
from src.analytics import source_quality as sq
from src.api.diagnostics import sources as route
from src.database import maintenance
from src.database.maintenance import MemoryShort
from src.database.models import Article, ArticleLink, Base, Keyword, KeywordMention, Source
from src.paths import instance_tag
from tests._app_engine import app_sqlite_engine

_VOCAB = 3000
_WORDS = [f"w{i:04d}" for i in range(2000)]
_LANGS = ["en"] * 60 + ["de"] * 14 + ["fr"] * 14 + ["zh"] * 6 + [None] * 6


def _store(path: Path, n_articles: int, *, per_source: int = 60) -> Session:
    """A plaintext store shaped like a field one, small: ``per_source`` articles a source, eleven source rows with
    no article for each one that has some, bodies of a few KB, 4 to 22 keyword rows an article, some external
    links, 2% quarantined, one article in a hundred with one keyword repeated (the pathology). Deterministic."""
    rng = random.Random(786)
    engine = app_sqlite_engine(path)
    Base.metadata.create_all(engine)
    n_src = max(4, n_articles // per_source)
    with engine.begin() as c:
        c.execute(insert(Source.__table__), [
            {"name": f"S{i}", "domain": ("newsletters.import.local" if i == 2 else f"s{i}.example"),
                 "source_type": ("newsletter" if i == 2 else "news"), "language": "en", "enabled": True,
                 "url": f"http://s{i}.example/feed"}
            for i in range(n_src * 12)
        ])
        c.execute(insert(Keyword.__table__), [{"term": f"Term{i}", "normalized_term": f"term{i}"} for i in range(_VOCAB)])
        articles: list[dict] = []
        mentions: list[dict] = []
        links: list[dict] = []

        def flush() -> None:
            for table, rows in ((Article.__table__, articles), (KeywordMention.__table__, mentions), (ArticleLink.__table__, links)):
                if rows:
                    c.execute(insert(table), rows)
                    rows.clear()

        for aid in range(1, n_articles + 1):
            sid = 1 + (aid % n_src)
            wc = rng.randint(3, 39) if rng.random() < 0.05 else int(rng.lognormvariate(6.0, 0.6))
            url = f"http://s{sid}.example/news/2026/12/article-{aid}-with-a-slug-of-usual-length"
            if rng.random() < 0.02:
                url = f"http://s{sid}.example/tag/topic-{aid}"  # a listing-shaped address
            articles.append({
                "id": aid, "url": url, "canonical_url": url, "source_id": sid, "title": f"Title {aid}",
                "content": " ".join(rng.choice(_WORDS) for _ in range(wc)), "hash": f"{aid:064x}", "word_count": wc,
                "language": rng.choice(_LANGS), "created_at": datetime(2026, 12, 1), "quarantined": rng.random() < 0.02,
            })
            if rng.random() < 0.9:
                for kid in rng.sample(range(1, _VOCAB - 50), rng.randint(4, 22)):
                    mentions.append({"keyword_id": kid, "article_id": aid, "source_id": sid,
                                         "count": 1 if rng.random() < 0.6 else rng.randint(2, 9)})
                if rng.random() < 0.01:
                    mentions.append({"keyword_id": _VOCAB - (sid % 50), "article_id": aid, "source_id": sid, "count": 60})
            for j in range(rng.choice([0, 0, 1, 3, 6, 25])):
                links.append({"article_id": aid, "url": f"http://o{j}.example/{aid}",
                                  "normalized_url": f"http://o{j}.example/{aid}", "link_type": "external"})
            if aid % 1000 == 0:
                flush()
        flush()
    return Session(engine)


def _pieces(resp, each=None) -> int:
    """Consume a streamed response piece by piece, as the server does (each piece is made in the threadpool);
    ``each`` gets every piece. Returns the number of bytes."""
    total = 0

    async def go() -> None:
        nonlocal total
        async for piece in resp.body_iterator:
            total += len(piece)
            if each is not None:
                each(piece)

    asyncio.run(go())
    return total


def _body(resp) -> bytes:
    got: list[bytes] = []
    _pieces(resp, got.append)
    return b"".join(got)


def _zip(zip_bytes: bytes) -> tuple[list[str], dict[str, bytes]]:
    """The member names in archive order and their bytes; the archive must be whole (every CRC checked)."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        assert z.testzip() is None
        return z.namelist(), {name: z.read(name) for name in z.namelist()}


def _members(zip_bytes: bytes) -> dict[str, bytes]:
    return _zip(zip_bytes)[1]


def _comment(zip_bytes: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        return z.comment


def _tree(d: Path) -> list[str]:
    return sorted(str(p.relative_to(d)) for p in d.rglob("*"))


@pytest.fixture
def no_files(tmp_path, monkeypatch):
    """Watches the three places a file of the export's making could land: the diagnostics folder next to the data,
    the temp folder, and any ``open`` for writing from Python. Returns a function that fails if any saw one."""
    diag = tmp_path / "diagnostics"
    temp = tmp_path / "temp"
    diag.mkdir()
    temp.mkdir()
    monkeypatch.setattr(kle, "export_dir", lambda: diag)
    instance_tag()  # the data folder's own tag is written on first use: not the export's, and not from the corpus
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    written: list[str] = []
    real_open = builtins.open
    others = tmp_path.parent  # every test's own folder in this worker's run sits here, this one's among them

    def _another_tests(file) -> bool:
        # Row 838: the spy is process-wide, so it also sees a thread an earlier test left running write into THAT
        # test's folder (seen on CI: a download retry timer's ``downloads.json.tmp``). The export cannot know those
        # folders, so a write there is never its own; a write anywhere else, this test's folder included, still counts.
        p = Path(str(file))
        return p.is_relative_to(others) and not p.is_relative_to(tmp_path)

    def spy(file, mode="r", *a, **kw):
        # The app's own error journal is not a file of the export's making: a memory stop is logged there, as any
        # warning is, when an earlier test in the run installed the journal (CI). It carries the stop's figures,
        # never a row, and it is the one file allowed here.
        if (any(c in str(mode) for c in "wax+") and not Path(str(file)).name.startswith("app_errors.json")
                and not _another_tests(file)):
            written.append(str(file))
        return real_open(file, mode, *a, **kw)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    for name in ("mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"):
        monkeypatch.setattr(tempfile, name, lambda *a, _n=name, **kw: written.append(_n) or (_ for _ in ()).throw(
            AssertionError(f"the export asked for a temporary file ({_n})")))

    def verify() -> None:
        assert written == [], written
        assert _tree(diag) == [] and _tree(temp) == []

    return verify


@pytest.fixture
def plenty(monkeypatch):
    """The memory stop reads a machine with plenty available, whatever this machine has."""
    monkeypatch.setattr(maintenance, "_available_mb", lambda: 4096.0)
    monkeypatch.setattr(maintenance, "_read_memory_floor_mb", lambda: 256.0)


# --------------------------------------------------------------------------- #
# Same output
# --------------------------------------------------------------------------- #

def _jsonl(rows) -> bytes:
    """A member as the export wrote it before it streamed: one ``dumps`` per row, joined, a final newline."""
    rows = list(rows)
    return ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")).encode("utf-8")


#: (bytes, sha256) of each member as the code BEFORE row 786 (origin/main at 107b5d9f0) wrote it for
#: ``_store(path, 1500)``, ``generated_at="2026-12-06T00:00:00", seed=7, floor=30``: taken by loading that commit's
#: ``src/analytics/source_quality.py`` beside this branch and calling its ``build_quality_report_files`` on the store
#: this file builds. A reference that is not this branch's code: the list-form functions the next test compares
#: with now run through the streaming ones. A deliberate change to the report's content (a new field, a README
#: sentence) changes these; then take them again from the code as it was BEFORE that change plus the change alone.
_MAIN_MEMBERS = {
    # that code's manifest plus ``still_names`` (row 1234), ``left_out`` and ``newsletters_checked`` (row 1370) (without them: 5303, ecda3824e758...)
    "manifest.json": (5722, "98b052c4c038e0091524a91114b6ade3f76ccc7c88a5a1831c563d3f1befed1b"),
    "per_language_health.json": (5843, "5a835e396d4bd7f82dc4bcaaf5d527fdb45261eb463db91b1e05e4753a3dea74"),
    "per_source_keywords.jsonl": (45914, "11dd6eacfe57292c61f9da72c3c2523a2656b968a50a4e936afcb8fe798745a8"),
    "per_source_summary.jsonl": (30942, "b7db7a6789e8567bb8df0472fba41f599f531c45bdabfb36db09e85581e75f70"),
    "keyword_outliers.jsonl": (260671, "550c306323181fce6f460b56739a4eb8c5c5e6636c026313543e7e445f350533"),
    "sample_articles.jsonl": (397206, "eea6d5b9e0586b1ff43f60a75aac230116c9eb2c803f851af134cb7eb8f31105"),
    "README.md": (6570, "786c5acc700c8e0ad6282e40a3a1de3a1f73931109d5daf7dfbd6e0f7c992f48"),
}


def test_every_member_has_the_bytes_the_code_before_row_786_wrote(tmp_path):
    s = _store(tmp_path / "small.db", 1500)
    files = sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00", seed=7, floor=30)
    assert {n: (len(b), hashlib.sha256(b).hexdigest()) for n, b in files.items()} == _MAIN_MEMBERS
    names, streamed = _zip(b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", seed=7, floor=30)))
    assert streamed == files and tuple(names) == sq.ZIP_MEMBER_ORDER


def test_every_member_equals_the_list_forms_on_a_small_store(tmp_path):
    """The stream, the flat arrays and the tallies give what the lists gave: each member is rebuilt here from the
    list-form functions the export used before (they are still the module's public ones) and compared whole."""
    s = _store(tmp_path / "small.db", 1500)
    files = sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00", seed=7, floor=30)
    assert tuple(files) == sq.REPORT_MEMBERS  # the members, in the order the zip has always listed them

    sources = {int(x.id): x for x in s.query(Source)}
    audited, excluded = sq.audited_source_ids(sources)
    stats = sq.collect_article_stats(s, audited_ids=audited)
    assert [vars(a) | {"url": None} for a in sq.iter_article_stats(s, audited_ids=audited)] == [
        vars(a) | {"url": None} for a in stats
    ] and [a.url for a in sq.iter_article_stats(s, audited_ids=audited)] == [a.url for a in stats]
    baselines = sq.build_baselines(stats, floor=30)
    outliers = sq.flag_outliers(stats, baselines, floor=30)
    assert len(outliers) > 300 and any(o["pathology_furniture_repetition"] for o in outliers)
    assert files["keyword_outliers.jsonl"] == _jsonl(outliers)

    source_to_articles: dict[int, list[int]] = {}
    for aid, sid, quarantined in s.query(Article.id, Article.source_id, Article.quarantined):
        if not quarantined and sid is not None:
            source_to_articles.setdefault(int(sid), []).append(int(aid))
    random_pick, skipped = sq.select_random_per_source(source_to_articles, seed=7)
    cheap = sq.select_cheap_signals(s, audited)
    assert cheap, "the fixture must exercise the cheap-signal selector"
    union = sq.build_sample_union(random_pick, sq.select_keyword_outliers(outliers), set(), cheap)
    newsletter_ids = {int(i) for (i,) in s.query(Source.id).filter(Source.domain == "newsletters.import.local")}
    records = sq.build_sample_records(s, union, newsletter_ids, include_newsletter_text=False)
    assert len(records) > 100 and any(r["text_head_gated"] for r in records)
    assert files["sample_articles.jsonl"] == _jsonl(records)

    by_source: dict[int, list] = {}
    for a in stats:
        by_source.setdefault(a.source_id, []).append(a)
    dists = sq.source_metric_distributions(by_source)
    keywords = [json.loads(ln) for ln in files["per_source_keywords.jsonl"].splitlines()]
    assert [k["source_id"] for k in keywords] == sorted(source_to_articles)
    assert all(k["metric_distributions"] == dists.get(k["source_id"], {}) for k in keywords)
    assert any(k["top_keywords"] for k in keywords)

    summary = [json.loads(ln) for ln in files["per_source_summary.jsonl"].splitlines()]
    out_by_source: dict[int, list[dict]] = {}
    for o in outliers:
        out_by_source.setdefault(o["source_id"], []).append(o)
    for row in summary:
        sid = row["source_id"]
        mine = out_by_source.get(sid, [])
        dims: dict[str, int] = {}
        for o in mine:
            for f in o["flagged_dimensions"]:
                dims[f["dimension"]] = dims.get(f["dimension"], 0) + 1
        assert row["article_count"] == len(source_to_articles[sid])
        assert row["outlier_count"] == (len(mine) if sid in audited else None)
        assert row["dominant_outlier_kind"] == (max(dims, key=lambda k: dims[k]) if dims else None)
        assert row["n_indexed"] == sum(1 for a in by_source.get(sid, []) if a.total_mentions > 0)
        assert row["listing_url_count"] == sum(
            1 for a in by_source.get(sid, []) if a.url and sq._classify_index_page(a.url) is not None
        )
        assert row["sampled_articles"] == [
            {"article_id": r["article_id"], "selection_method": r["selection_method"]}
            for r in records if r["source_id"] == sid
        ]
        assert row["domain"] == sources[sid].domain and row["qualification_status"] == sources[sid].status
    assert sum(r["listing_url_count"] for r in summary) > 0

    manifest = json.loads(files["manifest.json"])
    totals = manifest["corpus_totals"]
    assert "stopped" not in manifest
    assert totals["sources"] == len(sources) and totals["sources_with_articles"] == len(source_to_articles)
    assert totals["articles"] == sum(len(v) for v in source_to_articles.values())
    assert totals["articles_ratio_audited"] == len(stats) and totals["outlier_sampling_frame"] == len(outliers)
    assert totals["articles_keyword_indexed"] == sum(1 for a in stats if a.total_mentions > 0)
    assert totals["pathological_articles"] == sum(1 for o in outliers if o["pathology_furniture_repetition"])
    assert totals["sampled_articles"] == len(records) and totals["sources_skipped_zero_articles"] == skipped
    assert manifest["excluded_from_audit"]["sources_by_provenance_class"] == excluded
    assert manifest["selector_enrichment"] == sq.selector_enrichment(records)
    assert manifest["observed"]["pathology_rate_per_source"] == sq.build_observed(
        cross_df={}, furniture_ubiquity_cut=5, outliers=outliers,
        source_to_articles={k: v for k, v in source_to_articles.items() if k in audited},
    )["pathology_rate_per_source"]

    health = json.loads(files["per_language_health.json"])
    flagged = {o["article_id"] for o in outliers}
    for lang, cell in health.items():
        arts = [a for a in stats if a.language == lang]
        assert cell["n"] == len(arts) and cell["metric_distributions"] == json.loads(json.dumps(baselines[lang]))
        if cell["assessed"]:
            assert cell["pct_flagged"] == round(100.0 * sum(1 for a in arts if a.article_id in flagged) / len(arts), 2)
    assert {"en", "de", "zh", "unknown"} <= set(health) and health["zh"]["pct_flagged"] is None


def test_the_route_streams_the_same_members_and_writes_no_file(tmp_path, no_files, plenty):
    s = _store(tmp_path / "small.db", 600)
    resp = route.source_quality(download=True, seed=7, db=s)
    assert resp.status_code == 200 and resp.headers["content-type"] == "application/zip"
    assert resp.headers["content-disposition"].startswith('attachment; filename="oo-source-quality-')
    assert "x-oo-instance" in resp.headers and "content-length" not in resp.headers
    pieces: list[bytes] = []
    _pieces(resp, pieces.append)
    names, members = _zip(b"".join(pieces))
    no_files()
    assert tuple(names) == sq.ZIP_MEMBER_ORDER and names[-1] == "manifest.json"
    manifest = json.loads(members["manifest.json"])
    assert "stopped" not in manifest
    expected = sq.build_quality_report_files(s, generated_at=manifest["generated_at"], seed=7)
    assert members == expected and set(members) == set(sq.REPORT_MEMBERS)
    no_files()


def test_the_zip_comes_in_pieces_and_no_read_is_held_between_them(tmp_path):
    """The stream hands on what is ready instead of holding the archive, and between two pieces the export holds no
    read on the store: another connection writes and then empties the write-ahead log every time, which SQLite
    refuses (busy) while any reader still stands on an earlier state. A read held across the export is what grows
    the log during a long job."""
    path = tmp_path / "small.db"
    s = _store(path, 1500)
    other = sqlite3.connect(str(path), timeout=0)
    assert other.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    other.execute("CREATE TABLE probe_row786 (n INTEGER)")
    other.commit()
    sizes = []
    for piece in sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", seed=7, piece_bytes=4096):
        sizes.append(len(piece))
        other.execute("INSERT INTO probe_row786 VALUES (?)", (len(sizes),))
        other.commit()
        busy, _log, _moved = other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert busy == 0, f"a read was still held after piece {len(sizes)}"
    other.close()
    assert len(sizes) >= 5 and max(sizes[:-1]) < 4096 + 70_000  # a piece is the threshold plus one compressor flush
    _zip(b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", seed=7, piece_bytes=4096)))


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #

#: tracemalloc peak of the whole route above its starting point, response included, on the larger store (9,000
#: articles). Measured 2026-12-06 on Python 3.13: 5.0 MB (3.1 MB at 3,000 articles); the code before row 786
#: peaked at 32.8 MB on the same store, before its response was sent.
_PEAK_BOUND_MB = 8.0
#: Added peak per added article between the two stores. Measured: 319 bytes; before row 786: about 3,500 (11.4 MB
#: and 32.8 MB). What is
#: left is about 70 bytes of flat arrays an article, the transient sort of one cohort's values, and the rest per
#: SOURCE (this store adds a source with articles, and eleven without, every 60 articles): fingerprint terms, sample
#: bookkeeping, tallies, the outlet map.
_BYTES_PER_ADDED_ARTICLE = 600.0


def _route_peak(s: Session) -> tuple[int, dict]:
    """The peak of making AND consuming the response; only the last pieces are kept (the manifest is the last
    member, and the zip's directory follows it), so the test holds no copy of the archive either."""
    tail: list[bytes] = []

    def keep(piece: bytes) -> None:
        tail.append(piece)
        del tail[:-2]

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        resp = route.source_quality(download=True, seed=7, db=s)
        total = _pieces(resp, keep)
        peak = tracemalloc.get_traced_memory()[1] - before
        if peak > _PEAK_BOUND_MB * 1e6:  # say where it went, for a failure seen on one runner only
            _LAST_SEEN[:] = [f"{st.traceback[0].filename.rsplit('/', 2)[-1]} {st.size / 1e6:.1f} MB"
                             for st in tracemalloc.take_snapshot().statistics("filename")[:5]]
            _LAST_SEEN.append("threads: " + ", ".join(sorted(t.name for t in threading.enumerate())))
    finally:
        tracemalloc.stop()
    assert total > 0
    return peak, tail


#: Filled by :func:`_route_peak` when a peak is over the bound: the largest live allocations by file at the end of
#: the measurement and the threads alive then (tracemalloc counts every thread's allocations, not only the route's).
_LAST_SEEN: list[str] = []


def _peaks_in_a_fresh_process(folder: str, paths: list[str]) -> None:
    """Row 1080: the child side of the peak test. tracemalloc counts the allocations of EVERY thread of the process,
    so in a pytest worker a thread an earlier test left running (a retry timer, a queue thread) is counted inside
    this route's peak; on macOS CI that put 20.4 MB on the 9,000-article store when the test files around this one
    changed, with no change to the export. A process of its own holds only this test's threads. Prints the peaks,
    and what :func:`_route_peak` saw over the bound, as JSON on its last line; the stores are the parent's files."""
    maintenance._available_mb = lambda: 4096.0  # the ``plenty`` fixture's two settings: this process has no fixtures
    maintenance._read_memory_floor_mb = lambda: 256.0
    diag, temp = Path(folder) / "child-diagnostics", Path(folder) / "child-temp"
    diag.mkdir()
    temp.mkdir()
    kle.export_dir = lambda: diag
    tempfile.tempdir = str(temp)
    stores = [Session(app_sqlite_engine(p)) for p in paths]
    _pieces(route.source_quality(download=True, seed=7, db=stores[0]))  # stoplists and caches load once
    peaks, stopped = [], []
    for s in stores[1:]:
        peak, tail = _route_peak(s)
        peaks.append(peak)
        # a measured run that STOPPED (a memory stop, an error) would read small and prove nothing: the stop's
        # archive comment is the last bytes of the zip, which the kept tail holds
        stopped.append(b"oo-stopped" in b"".join(tail)[-64:])
    print(json.dumps({"peaks": peaks, "seen": _LAST_SEEN, "stopped": stopped, "files": _tree(diag) + _tree(temp)}))


def test_peak_memory_is_bounded_and_does_not_follow_the_article_count(tmp_path, no_files, plenty):
    small_n, large_n = 3000, 9000
    small = _store(tmp_path / "n.db", small_n)
    large = _store(tmp_path / "3n.db", large_n)
    _store(tmp_path / "warm.db", 200).close()
    root = Path(__file__).resolve().parents[1]
    paths = [str(tmp_path / n) for n in ("warm.db", "n.db", "3n.db")]
    code = ("import sys; from tests.test_source_quality_export_memory import _peaks_in_a_fresh_process as f; "
            "f(sys.argv[1], sys.argv[2:])")
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), *paths], cwd=str(root), capture_output=True, text=True,
        timeout=600, check=False, env={**os.environ, "PYTHONPATH": str(root), "OO_DATA_DIR": str(tmp_path / "child-data")},
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-4000:]
    child = json.loads(done.stdout.strip().splitlines()[-1])
    (peak_small, peak_large), _LAST_SEEN[:] = child["peaks"], child["seen"]
    assert child["stopped"] == [False, False] and child["files"] == [], child  # whole runs, and no file of their making
    no_files()
    for store, n in ((small, small_n), (large, large_n)):  # the whole work was done: the same route, kept this time
        totals = json.loads(_members(_body(route.source_quality(download=True, seed=7, db=store)))["manifest.json"])["corpus_totals"]
        assert totals["articles"] > 0.95 * n and totals["outlier_sampling_frame"] > 0.2 * n
    no_files()
    said = f"peak {peak_small / 1e6:.1f} MB at {small_n} articles, {peak_large / 1e6:.1f} MB at {large_n}; {_LAST_SEEN}"
    assert peak_large < _PEAK_BOUND_MB * 1e6, said
    per_added = (peak_large - peak_small) / (large_n - small_n)
    assert per_added < _BYTES_PER_ADDED_ARTICLE, f"{said}: {per_added:.0f} bytes per added article"
    # three times the articles (and three times the sources) is far from three times the memory: measured 1.6
    # times, where the code before row 786 measured 2.8
    assert peak_large < 2 * peak_small, said


# --------------------------------------------------------------------------- #
# The clean stop
# --------------------------------------------------------------------------- #

#: The members that carry corpus data, in the order the stream writes them (README and manifest follow).
_DATA_MEMBERS = ["keyword_outliers.jsonl", "sample_articles.jsonl", "per_source_keywords.jsonl",
                 "per_source_summary.jsonl", "per_language_health.json"]


def _stop_at(call_no: int):
    seen = {"n": 0}

    def check() -> None:
        seen["n"] += 1
        if seen["n"] >= call_no:
            raise MemoryShort("stopped this read after 3s: the machine was nearly out of memory (TEST)")

    return check, seen


def _stream(s: Session, check, *, stopped: bool = True, **kw) -> tuple[list[str], dict[str, bytes]]:
    """A streamed export read back; the archive comment marks a stopped one and only a stopped one, and it is the
    file's last bytes (what the Field data button reads)."""
    data = b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", check=check, **kw))
    assert _comment(data) == (sq.ZIP_STOPPED_COMMENT if stopped else b"")
    assert data.endswith(sq.ZIP_STOPPED_COMMENT) is stopped and sq.ZIP_STOPPED_COMMENT == b"oo-stopped"
    return _zip(data)


def test_a_stop_before_the_first_read_answers_with_a_manifest_that_says_so(tmp_path):
    s = _store(tmp_path / "small.db", 300)
    check, _seen = _stop_at(1)
    names, members = _stream(s, check)
    assert names == ["README.md", "manifest.json"]
    manifest = json.loads(members["manifest.json"])
    assert manifest["stopped"] == {
        "reason": "memory",
        "during": "sources",
        "detail": "stopped this read after 3s: the machine was nearly out of memory (TEST)",
        "members_complete": [],
        "members_incomplete": [],
        "members_absent": _DATA_MEMBERS,
    }
    assert "corpus_totals" not in manifest  # no figure is printed for work that was not done
    assert manifest["schema"] == sq.SCHEMA and manifest["generated_at"] == "2026-12-06T00:00:00"


def test_a_stop_at_any_moment_gives_a_whole_zip_that_names_what_is_complete_cut_short_and_absent(tmp_path):
    s = _store(tmp_path / "small.db", 600)
    whole = sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00", seed=7)
    # count the checks of a whole run, then stop at each of them in turn: whatever the moment, what comes back is
    # an archive that opens, with the manifest last, saying where it stopped and what each member is
    count, seen = _stop_at(10 ** 9)
    names, members = _stream(s, count, stopped=False, seed=7)
    assert tuple(names) == sq.ZIP_MEMBER_ORDER and members == whole
    stages, cut = [], []
    for call_no in range(1, seen["n"] + 1):
        check, _ = _stop_at(call_no)
        names, members = _stream(s, check, seed=7)
        assert names[-2:] == ["README.md", "manifest.json"], call_no
        manifest = json.loads(members["manifest.json"])
        stopped = manifest["stopped"]
        assert stopped["reason"] == "memory" and "corpus_totals" not in manifest, call_no
        stages.append(stopped["during"])
        present = names[:-2]
        assert present == stopped["members_complete"] + stopped["members_incomplete"], call_no
        assert sorted(stopped["members_absent"] + present) == sorted(_DATA_MEMBERS), call_no
        assert len(stopped["members_incomplete"]) <= 1
        for name in stopped["members_complete"]:
            assert members[name] == whole[name], (call_no, name)  # whole
        for name in stopped["members_incomplete"]:  # a prefix of the whole member that ends on a whole line
            got = members[name]
            assert len(got) < len(whole[name]) and whole[name].startswith(got), (call_no, name)
            assert got == b"" or got.endswith(b"\n"), (call_no, name)
            cut.append(name)
        assert members["README.md"] == whole["README.md"]
    order = ["sources", "article_stats", "keyword_outliers", "source_fingerprints", "sample", "per_source", "manifest"]
    assert stages == sorted(stages, key=order.index) and set(stages) == set(order)
    assert "sample_articles.jsonl" in cut, "a stop inside a member is exercised"


def test_a_stop_inside_the_outlier_records_is_named_as_cut_short(tmp_path, monkeypatch):
    s = _store(tmp_path / "small.db", 1500)
    monkeypatch.setattr(sq, "_CHECK_EVERY", 100)
    whole = sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00", seed=7)
    seen = {"n": 0, "armed": False}

    def check() -> None:
        seen["n"] += 1
        if seen["armed"] and seen["n"] >= seen["at"]:
            raise MemoryShort("stopped this read after 3s: the machine was nearly out of memory (TEST)")

    _stream(s, check, stopped=False, seed=7)
    total = seen["n"]
    found = False
    for at in range(1, total + 1):
        seen.update(n=0, armed=True, at=at)
        names, members = _stream(s, check, seed=7)
        stopped = json.loads(members["manifest.json"])["stopped"]
        if stopped["members_incomplete"] == ["keyword_outliers.jsonl"]:
            got = members["keyword_outliers.jsonl"]
            assert 0 < len(got) < len(whole["keyword_outliers.jsonl"]) and whole["keyword_outliers.jsonl"].startswith(got)
            assert got.endswith(b"\n") and stopped["during"] == "keyword_outliers" and stopped["members_complete"] == []
            found = True
            break
    assert found


_SECRET_WORDS = "could not read /srv/corpus/data: Title 17 of the corpus"


def test_an_error_at_any_moment_also_ends_in_a_whole_zip_that_says_so(tmp_path, caplog):
    """Not a memory stop: the same ending, reason ``error``. The manifest carries the error's CLASS only (its words
    can quote a row or a path, and this file is sent away); the words and the traceback go to this machine's log."""
    s = _store(tmp_path / "small.db", 600)
    whole = sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00", seed=7)
    count, seen = _stop_at(10 ** 9)
    _stream(s, count, stopped=False, seed=7)
    stages = set()
    for call_no in range(1, seen["n"] + 1):
        n = {"n": 0}

        def check(call_no=call_no, n=n) -> None:
            n["n"] += 1
            if n["n"] >= call_no:
                raise LookupError(_SECRET_WORDS)

        caplog.clear()
        data = b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", check=check, seed=7))
        assert _comment(data) == b"oo-stopped" and _SECRET_WORDS.encode() not in data
        names, members = _zip(data)
        stopped = json.loads(members["manifest.json"])["stopped"]
        assert names[-2:] == ["README.md", "manifest.json"] and stopped["reason"] == "error", call_no
        assert stopped["detail"] == "LookupError"
        assert names[:-2] == stopped["members_complete"] + stopped["members_incomplete"]
        assert sorted(stopped["members_absent"] + names[:-2]) == sorted(_DATA_MEMBERS)
        for name in stopped["members_complete"]:
            assert members[name] == whole[name]
        for name in stopped["members_incomplete"]:
            assert whole[name].startswith(members[name]) and (members[name] == b"" or members[name].endswith(b"\n"))
        stages.add(stopped["during"])
        logged = [r for r in caplog.records if "source-quality export stopped by an error" in r.getMessage()]
        assert len(logged) == 1 and stopped["during"] in logged[0].getMessage() and "LookupError" in logged[0].getMessage()
    assert stages == {"sources", "article_stats", "keyword_outliers", "source_fingerprints", "sample", "per_source", "manifest"}


def test_the_bytes_form_raises_an_error_and_the_stream_raises_what_it_cannot_finish(tmp_path, monkeypatch):
    """Two things still raise. The bytes-returning form (no reader is waiting on a response that has begun), and a
    failure of the FINISHING itself: then what was handed on has no end-of-archive record, which is what the Field
    data button checks before it saves."""
    s = _store(tmp_path / "small.db", 300)
    monkeypatch.setattr(sq, "select_random_per_source", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("not a memory stop")))
    with pytest.raises(RuntimeError):
        sq.build_quality_report_files(s, generated_at="2026-12-06T00:00:00")
    names, members = _zip(b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00")))
    assert json.loads(members["manifest.json"])["stopped"]["reason"] == "error" and names[0] == "keyword_outliers.jsonl"

    monkeypatch.setattr(sq, "_readme", lambda: (_ for _ in ()).throw(OSError("the ending failed too")))
    got: list[bytes] = []
    with pytest.raises(OSError, match="the ending failed too"):
        for piece in sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", piece_bytes=1024):
            got.append(piece)
    assert got and b"PK\x05\x06" not in b"".join(got)[-64:]
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(b"".join(got)))


def test_the_route_stops_at_the_memory_guards_floor_with_a_whole_zip_that_says_so(tmp_path, no_files, monkeypatch):
    """The route's check is the app's memory stop: at or under the memory guard's floor the answer is still a
    zip that opens, saying it stopped, with the stop's own sentence and numbers."""
    s = _store(tmp_path / "small.db", 1500)
    readings = iter([4096.0] * 6)
    monkeypatch.setattr(maintenance, "_available_mb", lambda: next(readings, 100.0))
    monkeypatch.setattr(maintenance, "_read_memory_floor_mb", lambda: 256.0)
    names, members = _zip(_body(route.source_quality(download=True, seed=7, db=s)))
    no_files()
    manifest = json.loads(members["manifest.json"])
    stopped = manifest["stopped"]
    assert names[-1] == "manifest.json" and stopped["reason"] == "memory" and stopped["during"] != "sources"
    assert "100 MB available" in stopped["detail"] and "256 MB floor" in stopped["detail"]
    assert set(members) == {"manifest.json", "README.md", *stopped["members_complete"], *stopped["members_incomplete"]}
    assert stopped["members_absent"] and "corpus_totals" not in manifest

    # and a machine whose memory cannot be read is never stopped
    monkeypatch.setattr(maintenance, "_available_mb", lambda: None)
    whole = _members(_body(route.source_quality(download=True, seed=7, db=s)))
    assert set(whole) == set(sq.REPORT_MEMBERS) and "stopped" not in json.loads(whole["manifest.json"])


# --------------------------------------------------------------------------- #
# The reader gone
# --------------------------------------------------------------------------- #

def _counted(monkeypatch, s: Session) -> dict:
    """Counts the route's checks (one per page of rows read) and the closes of its session."""
    seen = {"checks": 0, "closed": 0}
    real_close = s.close

    def close() -> None:
        seen["closed"] += 1
        real_close()

    monkeypatch.setattr(s, "close", close)

    def check(**kw) -> None:
        seen["checks"] += 1
        if "then" in seen:
            seen["then"]()

    monkeypatch.setattr(maintenance, "raise_if_memory_short", check)
    return seen


def test_a_disconnect_stops_the_reads_at_the_next_page_and_closes_the_session(tmp_path, monkeypatch):
    s = _store(tmp_path / "small.db", 3000)
    seen = _counted(monkeypatch, s)
    _pieces(route.source_quality(download=True, seed=7, db=s))
    whole_run = seen["checks"]
    assert whole_run > 20 and seen["closed"] == 1

    # the reader goes while a piece is being made (here: at the fifth page): no further page is read
    seen.update(checks=0, closed=0)
    resp = route.source_quality(download=True, seed=7, db=s)
    seen["then"] = lambda: resp._gone.set() if seen["checks"] == 5 else None
    assert _pieces(resp) == 0  # the stream just ends: nothing was ready, and no error is raised into the server
    assert seen["checks"] == 5 and seen["closed"] == 1


def test_the_server_reporting_a_disconnect_ends_the_export(tmp_path, monkeypatch):
    """Through the response's own ASGI call, as uvicorn drives it (ASGI spec 2.3: the response listens for
    ``http.disconnect`` while it streams). The reader is gone from the start."""
    s = _store(tmp_path / "small.db", 3000)
    seen = _counted(monkeypatch, s)
    _pieces(route.source_quality(download=True, seed=7, db=s))
    whole_run = seen["checks"]
    seen.update(checks=0, closed=0)
    resp = route.source_quality(download=True, seed=7, db=s)
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(resp({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
    assert seen["closed"] >= 1 and seen["checks"] <= 2 < whole_run  # at most the page being read when it was told
    assert not any(m["type"] == "http.response.body" and m.get("body") for m in sent)  # no part of the corpus left


def test_a_stream_abandoned_between_two_pieces_is_closed_with_its_session(tmp_path, monkeypatch):
    s = _store(tmp_path / "small.db", 1500)
    seen = _counted(monkeypatch, s)
    monkeypatch.setattr(sq, "ZIP_PIECE_BYTES", 2048)
    resp = route.source_quality(download=True, seed=7, db=s)
    sent: list[dict] = []
    first_piece = asyncio.Event()

    async def receive() -> dict:
        await first_piece.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            first_piece.set()

    async def go() -> None:
        nonlocal first_piece
        first_piece = asyncio.Event()
        await resp({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)

    asyncio.run(go())
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert 0 < len(body) < 100_000 and seen["closed"] >= 1
    assert not any(m["type"] == "http.response.body" and m.get("more_body") is False for m in sent)
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(body))


# --------------------------------------------------------------------------- #
# Through the app's own middleware, and the button
# --------------------------------------------------------------------------- #

def _through_the_app(s: Session):
    """GET the route on the real application: every ``@app.middleware("http")`` layer and the rate limiter are in
    front of it, which is where a failure after the first bytes turned into a clean 200 with half a zip."""
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.database.session import get_db

    def _db():
        yield s

    app.dependency_overrides[get_db] = _db
    try:
        return TestClient(app).get("/api/diagnostics/source-quality?download=1&seed=7")
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_through_the_apps_middleware_an_error_after_the_first_piece_arrives_as_a_whole_zip_that_says_so(tmp_path, monkeypatch):
    s = _store(tmp_path / "small.db", 1500)
    monkeypatch.setattr(sq, "ZIP_PIECE_BYTES", 2048)
    seen = {"n": 0, "pieces_before": None}
    real_take = sq._Outbox.take

    def take(self):
        seen["taken"] = seen.get("taken", 0) + 1
        return real_take(self)

    monkeypatch.setattr(sq._Outbox, "take", take)

    def check(**kw) -> None:
        seen["n"] += 1
        if seen.get("taken", 0) >= 1:  # at least one piece has left: the status line and headers are gone
            seen["pieces_before"] = seen["taken"]
            raise RuntimeError(_SECRET_WORDS)

    monkeypatch.setattr(maintenance, "raise_if_memory_short", check)
    got = _through_the_app(s)
    assert seen["pieces_before"] and seen["pieces_before"] >= 1
    assert got.status_code == 200 and got.headers["content-type"] == "application/zip"
    assert _comment(got.content) == b"oo-stopped" and got.content.endswith(b"oo-stopped")
    names, members = _zip(got.content)
    stopped = json.loads(members["manifest.json"])["stopped"]
    assert names[-1] == "manifest.json" and stopped["reason"] == "error" and stopped["detail"] == "RuntimeError"
    assert stopped["members_incomplete"] or stopped["members_complete"]
    assert _SECRET_WORDS.encode() not in got.content


def test_through_the_apps_middleware_a_memory_stop_and_a_whole_export(tmp_path, monkeypatch):
    s = _store(tmp_path / "small.db", 1500)
    readings = iter([4096.0] * 6)
    monkeypatch.setattr(maintenance, "_available_mb", lambda: next(readings, 100.0))
    monkeypatch.setattr(maintenance, "_read_memory_floor_mb", lambda: 256.0)
    got = _through_the_app(s)
    assert got.status_code == 200 and _comment(got.content) == b"oo-stopped"
    stopped = json.loads(_members(got.content)["manifest.json"])["stopped"]
    assert stopped["reason"] == "memory" and "100 MB available" in stopped["detail"]

    monkeypatch.setattr(maintenance, "_available_mb", lambda: 4096.0)
    whole = _through_the_app(s)
    names, members = _zip(whole.content)
    assert whole.status_code == 200 and _comment(whole.content) == b"" and tuple(names) == sq.ZIP_MEMBER_ORDER
    assert "stopped" not in json.loads(members["manifest.json"])


def test_the_button_reads_the_end_of_the_zip_before_saving_it(tmp_path):
    """``tests/field_data_zip_end_node_test.js`` EXECUTES the shipped button code against the ends of zips this
    writer made: whole -> Done; stopped -> Done with the existing "(stopped early — partial)"; no end record ->
    the existing "Stopped after N files" line, the file not saved and nothing after it fetched."""
    s = _store(tmp_path / "small.db", 300)
    whole = b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00"))
    check, _ = _stop_at(4)
    stopped = b"".join(sq.iter_quality_report_zip(s, generated_at="2026-12-06T00:00:00", check=check))
    assert _comment(stopped) == b"oo-stopped" and _comment(whole) == b""
    tails = {"whole": whole[-300:].hex(), "stopped": stopped[-300:].hex(), "broken": whole[:-22][-300:].hex()}
    if shutil.which("node") is None:
        pytest.skip("node is not installed: the button's reading of the zip ending is not executed here")
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        ["node", str(root / "tests" / "field_data_zip_end_node_test.js")],
        capture_output=True, text=True, timeout=120, check=False, env={**os.environ, "OO_ZIP_TAILS": json.dumps(tails)},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "11 checks passed" in done.stdout
    js = (root / "src" / "static" / "app-diagnostics.js").read_text(encoding="utf-8")
    assert '"oo-stopped"' in js  # the token the button looks for is the writer's
