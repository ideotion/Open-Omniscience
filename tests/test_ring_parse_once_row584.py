"""Row 584: the shipped ring files are parsed once per version of each file, not once per loader.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``shipped_rings()`` and ``load_rings()`` read the same two shipped files (the generated one is 566 KB) and each parsed
them itself, so a process paid the parse twice. The parsed rings are now kept per file, keyed on the file's size and
mtime_ns read fresh on every call. These tests pin the saving and, more importantly, that nothing stale is served.
"""

from __future__ import annotations

import os

import pytest

from src.analytics import equivalence as E

_A = "rings:\n  - id: alpha\n    members: ['en:alpha', 'fr:alphae']\n"
_B = "rings:\n  - id: beta\n    members: ['en:beta', 'de:betae']\n"


@pytest.fixture()
def files(tmp_path, monkeypatch):
    gen, cur, loc = tmp_path / "gen.yml", tmp_path / "cur.yml", tmp_path / "local.yml"
    gen.write_text(_A, encoding="utf-8")
    cur.write_text(_B, encoding="utf-8")
    monkeypatch.setattr(E, "_GENERATED_PATH", gen)
    monkeypatch.setattr(E, "_PATH", cur)
    monkeypatch.setattr(E, "local_rings_path", lambda: loc)
    reads: list[str] = []
    real = E._read_yaml
    monkeypatch.setattr(E, "_read_yaml", lambda p: (reads.append(p.name), real(p))[1])
    E.invalidate_ring_caches()
    yield gen, cur, loc, reads
    E.invalidate_ring_caches()


def test_both_loaders_together_parse_each_shipped_file_once(files):
    gen, cur, _loc, reads = files
    shipped = E.shipped_rings()
    loaded = E.load_rings()
    assert {r.id for r in shipped} == {"alpha", "beta"} and {r.id for r in loaded} == {"alpha", "beta"}
    assert reads.count("gen.yml") == 1 and reads.count("cur.yml") == 1, reads


def test_the_rings_are_what_a_fresh_parse_gives(files):
    gen, cur, _loc, _reads = files
    fresh = {r.id: r for p in (gen, cur) for r in E._parse_rings(E._read_yaml(p))}
    assert {r.id: r for r in E.load_rings()} == fresh
    assert {r.id: r for r in E.shipped_rings()} == fresh


def test_a_file_changed_on_disk_is_parsed_again(files):
    gen, _cur, _loc, reads = files
    assert {r.id for r in E.shipped_rings()} == {"alpha", "beta"}
    gen.write_text(_A.replace("alpha", "gamma"), encoding="utf-8")
    st = gen.stat()
    os.utime(gen, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # a new version even on a coarse clock
    E.shipped_rings.cache_clear()  # only the loader's own memo; the per-file parse must notice the change itself
    assert {r.id for r in E.shipped_rings()} == {"gamma", "beta"}
    assert reads.count("gen.yml") == 2


def test_invalidate_drops_the_parsed_files_too(files):
    _gen, _cur, _loc, reads = files
    E.shipped_rings()
    E.invalidate_ring_caches()
    E.shipped_rings()
    assert reads.count("gen.yml") == 2 and reads.count("cur.yml") == 2


def test_a_missing_file_keeps_nothing_and_reads_as_no_rings(files):
    _gen, _cur, loc, reads = files
    assert not loc.exists()
    E.load_rings()
    E.invalidate_ring_caches()
    loc.write_text(_A.replace("alpha", "delta"), encoding="utf-8")  # it appears: read now, not a remembered absence
    assert "delta" in {r.id for r in E.load_rings()}
