"""Row 1457: past a size, one more robots.txt verdict is added to the kept ones, not a reason to rewrite them all."""

from __future__ import annotations

import json
import time

import pytest

import src.ingest as ingest


def _entry(body: str = "User-agent: *\nDisallow: /private\n", **more) -> dict:
    return {"kind": "parsed", "body": body, "fetched_at": time.time(), "cause": None, "fails": 0, "ttl": None, **more}


def _add(path, host, body="User-agent: *\nDisallow: /new\n"):
    ingest._persist_robots_entry(path, host, kind="parsed", body=body)


def _loaded(path):
    return ingest._load_persisted_robots(path, now_monotonic=time.monotonic)


@pytest.fixture
def large(tmp_path):
    path = tmp_path / "robots_cache.json"
    path.write_text(json.dumps({f"https://h{n}.example": _entry("# " + "x" * 3000) for n in range(100)}), encoding="utf-8")
    return path


def test_a_small_file_is_written_whole_as_before(tmp_path):
    path = tmp_path / "robots_cache.json"
    _add(path, "https://a.example")
    _add(path, "https://b.example")
    assert sorted(json.loads(path.read_text(encoding="utf-8"))) == ["https://a.example", "https://b.example"]
    assert not ingest._robots_added(path).exists()


def test_a_large_one_is_left_alone_and_the_last_word_on_a_host_wins(large):
    before = large.read_bytes()
    _add(large, "https://h1.example", "User-agent: *\nDisallow: /first\n")
    _add(large, "https://h1.example")
    _add(large, "https://new.example")
    assert large.read_bytes() == before
    assert ingest._robots_added(large).stat().st_size < 1000
    loaded = _loaded(large)
    assert len(loaded) == 101 and loaded["https://h1.example"][0].can_fetch("x", "https://h1.example/first")
    assert not loaded["https://h1.example"][0].can_fetch("x", "https://h1.example/new")


def test_what_was_added_is_folded_in_once_it_is_as_large(large):
    size = large.stat().st_size
    for n in range(200):
        _add(large, f"https://n{n}.example", "# " + "y" * 3000)
    assert ingest._robots_added(large).stat().st_size <= large.stat().st_size and large.stat().st_size > 1.9 * size
    assert len(_loaded(large)) == 300


def test_the_number_of_hosts_kept_is_still_bounded(large, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_CACHE_MAX", 120)
    for n in range(300):
        _add(large, f"https://n{n}.example", "# " + "y" * 3000)
    assert len(json.loads(large.read_text(encoding="utf-8"))) == 120


def test_a_line_cut_short_costs_one_host(large):
    _add(large, "https://a.example")
    with ingest._robots_added(large).open("a", encoding="utf-8") as out:
        out.write('{"https://cut.example": {"kind": "par')
    _add(large, "https://b.example")
    loaded = _loaded(large)
    assert set(loaded) - {f"https://h{n}.example" for n in range(100)} == {"https://a.example", "https://b.example"}


def test_ended_between_the_two_files_nothing_is_lost(large):
    _add(large, "https://a.example")
    added = ingest._robots_added(large).read_bytes()
    newer = {"https://a.example": _entry("User-agent: *\nDisallow: /later\n")}
    ingest._write_robots_sidecar(large, {**ingest._robots_sidecar(large), **newer})
    assert not ingest._robots_added(large).exists()
    ingest._robots_added(large).write_bytes(added)
    loaded = _loaded(large)
    assert len(loaded) == 101 and not loaded["https://a.example"][0].can_fetch("x", "https://a.example/later")


@pytest.mark.parametrize("where", ["in the whole file", "in an added line"])
def test_an_answer_from_before_the_clock_was_set_back_loses_to_a_newer_one(large, where):
    ahead = {"https://a.example": _entry("User-agent: *\nAllow: /\n", fetched_at=time.time() + 30 * 86400)}
    if where == "in the whole file":
        large.write_text(json.dumps({**json.loads(large.read_text(encoding="utf-8")), **ahead}), encoding="utf-8")
    else:
        ingest._robots_added(large).write_text(json.dumps(ahead) + "\n", encoding="utf-8")
    assert _loaded(large).get("https://a.example") is None, "its age is not known, so the host is asked again"
    _add(large, "https://a.example")
    assert not _loaded(large)["https://a.example"][0].can_fetch("x", "https://a.example/new")


@pytest.mark.parametrize("bad", [None, 5, [1], {"body": 7, "fetched_at": 1.0}, {"kind": "allow_all"}])
def test_a_damaged_entry_costs_only_itself(tmp_path, bad):
    path = tmp_path / "robots_cache.json"
    path.write_text(json.dumps({"https://bad.example": bad, "https://b.example": _entry()}), encoding="utf-8")
    _add(path, "https://a.example")
    assert sorted(json.loads(path.read_text(encoding="utf-8"))) == ["https://a.example", "https://b.example"]


def test_the_rules_kept_are_bounded_in_all_the_oldest_out_first(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_KEPT_MAX_CHARS", 1000)
    path = tmp_path / "robots_cache.json"
    for n in range(5):
        _add(path, f"https://h{n}.example", "#" * 400)
    assert sorted(json.loads(path.read_text(encoding="utf-8"))) == ["https://h3.example", "https://h4.example"]


def test_a_new_fetcher_reads_the_file_once_and_knows_what_was_added(large, monkeypatch):
    ingest._persist_robots_entry(large, "https://down.example", kind="disallow_all", body=None, cause="refused", fails=3, ttl=3600.0)
    real, reads = ingest._robots_sidecar, []
    monkeypatch.setattr(ingest, "_robots_sidecar", lambda path: reads.append(path) or real(path))
    fetcher = ingest.EthicalFetcher(robots_cache_path=large)
    assert reads == [large]
    assert fetcher._robots["https://down.example"][0] is None
    assert (fetcher._robots_cause["https://down.example"], fetcher._robots_fails["https://down.example"]) == ("refused", 3)


@pytest.mark.parametrize("dated", [0, 86400, None], ids=["now", "ahead", "undated"])
def test_a_name_and_password_an_older_build_kept_leave_both_files(large, dated):
    old = _entry(fetched_at=time.time() + dated) if dated is not None else {"kind": "allow_all"}
    raw = json.loads(large.read_text(encoding="utf-8"))
    large.write_text(json.dumps({**raw, "https://alice:pw@old.example": old}), encoding="utf-8")
    ingest._robots_added(large).write_text(json.dumps({"https://bob:pw@old.example": old}) + "\n", encoding="utf-8")
    fetcher = ingest.EthicalFetcher(robots_cache_path=large)
    assert "pw@" not in large.read_text(encoding="utf-8") and not ingest._robots_added(large).exists()
    assert len(fetcher._robots) == 100
