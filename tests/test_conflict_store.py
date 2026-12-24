"""UCDP conflict events in the library (row 1149, 0.8 row A, S08-01 S1): the file checks, the atomic release swap, the fetch's
refusals and the offline import. Fixtures only: the build sandbox cannot reach ucdp.uu.se (the coordinator's 2026-12-18 ruling).
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.conflict import fetch as F
from src.conflict import files as R
from src.conflict import store as S
from src.conflict.gw import FORMER_STATES, GW_TO_ISO2, iso2_for
from src.conflict.ucdp import ParseTally, parse_ged_csv
from src.database.models import ConflictDataset, ConflictEvent
from tests._app_engine import app_sqlite_engine

FIXTURE = Path(__file__).parent / "fixtures" / "conflict" / "ucdp_ged_sample.csv"
HEADER = FIXTURE.read_bytes().split(b"\n", 1)[0]


def _csv(n: int, *, start: int = 1, gw: int = 625, best: int = 5) -> bytes:
    """``n`` well-formed events in UCDP's column layout (the fixture's header), ids from ``start``."""
    cols = HEADER.decode().split(",")
    out = [HEADER.decode()]
    for i in range(start, start + n):
        row = dict.fromkeys(cols, "")
        row.update({"id": str(i), "type_of_violence": "1", "conflict_new_id": "1", "conflict_name": "Sudan: Government",
                    "dyad_name": "Government of Sudan - RSF", "side_a": "Government of Sudan", "side_b": "RSF",
                    "country": "Sudan", "country_id": str(gw), "region": "Africa", "date_start": "2025-01-02",
                    "date_end": "2025-01-02", "latitude": "15.5", "longitude": "32.5", "best": str(best),
                    "low": str(best - 1), "high": str(best + 3), "where_description": "Khartoum"})
        out.append(",".join(row[c] for c in cols))
    return ("\n".join(out) + "\n").encode()


def _zip(member: str, data: bytes, *extra: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(member, data)
        for name, body in extra:
            z.writestr(name, body)
    return buf.getvalue()


@pytest.fixture()
def factory(tmp_path):
    engine = app_sqlite_engine(tmp_path / "lib.db")
    ConflictDataset.__table__.create(engine)
    ConflictEvent.__table__.create(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


def _load(factory, data: bytes, name: str, **kw):
    rel = R.check_release(data, name)
    tally = ParseTally()
    with rel.open() as stream:
        events = parse_ged_csv(stream, dataset=rel.dataset, version=rel.version, tally=tally)
        return S.load_release(factory, events, dataset=rel.dataset, version=rel.version, origin=kw.pop("origin", "file"),
                              tally=tally, **kw)


def _rows(factory, dataset=None):
    with factory() as s:
        q = s.query(ConflictEvent.dataset, ConflictEvent.version)
        if dataset:
            q = q.filter(ConflictEvent.dataset == dataset)
        return sorted(set(q.all())), q.count()


# --------------------------------------------------------------------------- #
# The file checks (the same for a fetched and an imported file)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name,expected", [
    ("GEDEvent_v26_1.csv", ("ged", "26.1")),
    ("GEDEvent_v26_0_10.csv", ("candidate", "26.0.10")),
    ("GEDEvent_v25_0_1.csv", ("candidate", "25.0.1")),
    ("gedevent_v26_1.csv", ("ged", "26.1")),
    ("GEDEvent_v26_2.csv", None), ("GEDEvent_v26_0_13.csv", None), ("GEDEvent_v26_0_0.csv", None),
    ("ged261.csv", None), ("../GEDEvent_v26_1.csv", None), ("", None),
])
def test_the_version_comes_from_ucdps_own_file_name(name, expected):
    assert R.release_of(name) == expected


def test_a_zip_with_one_release_member_passes_and_names_its_version():
    rel = R.check_release(_zip("GEDEvent_v26_1.csv", _csv(3)))
    assert (rel.dataset, rel.version, rel.zipped) == ("ged", "26.1", True)


def test_a_bare_candidate_csv_passes_with_its_name():
    rel = R.check_release(_csv(2), "GEDEvent_v26_0_10.csv")
    assert (rel.dataset, rel.version, rel.zipped) == ("candidate", "26.0.10", False)


@pytest.mark.parametrize("data,name,says", [
    (b"<!DOCTYPE html><html><body>Not found</body></html>", "GEDEvent_v26_1.csv", "HTML page"),
    (b"", "GEDEvent_v26_1.csv", "empty file"),
    (b'{"error": "token required"}', "GEDEvent_v26_1.csv", "not a UCDP release"),
    (b"PK\x03\x04garbage", None, "directory is missing"),
    (_csv(2), "events.csv", "not named like"),
    (_csv(2), None, "not named like"),
    (HEADER.replace(b",best,", b",bestish,") + b"\n1\n", "GEDEvent_v26_1.csv", "lacks the columns best"),
    (b"a,b\n1,2\n", "GEDEvent_v26_1.csv", "lacks the columns id"),
])
def test_what_is_not_a_release_is_refused_saying_what_was_found(data, name, says):
    with pytest.raises(R.ReleaseRefused, match=says):
        R.check_release(data, name)


def test_a_zip_of_several_files_or_a_misnamed_member_is_refused():
    with pytest.raises(R.ReleaseRefused, match="holds 2 entries"):
        R.check_release(_zip("GEDEvent_v26_1.csv", _csv(1), ("readme.txt", b"x")))
    with pytest.raises(R.ReleaseRefused, match="not named like"):
        R.check_release(_zip("other.csv", _csv(1)))


def test_a_decompression_bomb_is_refused_before_it_is_decompressed():
    bomb = _zip("GEDEvent_v26_1.csv", HEADER + b"\n" + b"0" * 5_000_000)
    with pytest.raises(R.ReleaseRefused, match="far more than its compressed size"):
        R.check_release(bomb)


def test_a_file_past_the_bound_is_refused_before_any_other_check(monkeypatch):
    monkeypatch.setattr(R, "MAX_FILE_BYTES", 100)
    with pytest.raises(R.ReleaseRefused, match="more than the 100"):
        R.check_release(_csv(5), "GEDEvent_v26_1.csv")


# --------------------------------------------------------------------------- #
# The atomic swap
# --------------------------------------------------------------------------- #


def test_a_first_load_keeps_the_rows_the_licence_and_the_country(factory):
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), None, origin="fetch")
    assert out["state"] == "loaded" and out["events"] == 5 and out["replaced_version"] is None
    with factory() as s:
        ds = s.get(ConflictDataset, "ged")
        assert (ds.version, ds.origin, ds.events) == ("26.1", "fetch", 5)
        assert "CC BY 4.0" in ds.attribution and "26.1" in ds.attribution and "Uppsala Conflict Data Program" in ds.attribution
        ev = s.query(ConflictEvent).first()
        assert (ev.iso2, ev.deaths_low, ev.deaths_best, ev.deaths_high) == ("SD", 4, 5, 8)


def test_a_newer_release_replaces_the_older_and_says_so(factory):
    _load(factory, _csv(5), "GEDEvent_v25_1.csv")
    out = _load(factory, _csv(3, start=100), "GEDEvent_v26_1.csv")
    assert (out["replaced_version"], out["replaced_events"], out["old_rows_removed"]) == ("25.1", 5, 5)
    assert _rows(factory) == ([("ged", "26.1")], 3)


def test_the_same_release_twice_is_not_loaded_again(factory):
    _load(factory, _csv(5), "GEDEvent_v26_1.csv")
    assert _load(factory, _csv(5), "GEDEvent_v26_1.csv")["state"] == "already_held"
    assert _rows(factory) == ([("ged", "26.1")], 5)


def test_ged_and_candidate_are_kept_apart(factory):
    _load(factory, _csv(5), "GEDEvent_v26_1.csv")
    _load(factory, _csv(2, start=900), "GEDEvent_v26_0_10.csv")
    assert _rows(factory, "ged") == ([("ged", "26.1")], 5)
    assert _rows(factory, "candidate") == ([("candidate", "26.0.10")], 2)
    with factory() as st:
        held = S.status(st)["datasets"]
    assert held["candidate"]["status"] == "preliminary" and held["ged"]["status"] == "final"


def test_a_stopped_load_leaves_the_older_release_live_and_whole(factory, monkeypatch):
    monkeypatch.setattr(S, "BATCH", 2)
    _load(factory, _csv(5), "GEDEvent_v25_1.csv")
    calls = {"n": 0}

    def stopping():
        calls["n"] += 1
        return calls["n"] >= 2

    with pytest.raises(InterruptedError):
        _load(factory, _csv(9, start=100), "GEDEvent_v26_1.csv", stopping=stopping)
    assert _rows(factory) == ([("ged", "25.1")], 5)
    with factory() as s:
        assert s.get(ConflictDataset, "ged").version == "25.1"


def test_a_file_that_breaks_halfway_leaves_the_older_release_live(factory, monkeypatch):
    monkeypatch.setattr(S, "BATCH", 2)
    _load(factory, _csv(5), "GEDEvent_v25_1.csv")
    good = _csv(6, start=100)
    broken = good + b"\xff\xfe not utf-8 \xff\n"
    rel = R.check_release(broken, "GEDEvent_v26_1.csv")
    with rel.open() as stream, pytest.raises(Exception):  # noqa: B017 - the parser's own format error, whatever its class
        S.load_release(factory, parse_ged_csv(stream, dataset="ged", version="26.1", tally=ParseTally()),
                       dataset="ged", version="26.1", origin="file", tally=ParseTally())
    assert _rows(factory) == ([("ged", "25.1")], 5)


def test_rows_a_crash_left_behind_are_removed_and_never_read(factory):
    _load(factory, _csv(3), "GEDEvent_v25_1.csv")
    with factory() as s:  # a crash mid-load: rows of a version no dataset row names
        s.add(ConflictEvent(dataset="ged", version="26.1", event_id=77))
        s.commit()
        assert S.status(s)["datasets"]["ged"]["events"] == 3
    out = _load(factory, _csv(3), "GEDEvent_v25_1.csv")
    assert out["state"] == "already_held" and out["leftovers_removed"] == 1
    assert _rows(factory) == ([("ged", "25.1")], 3)


def test_a_file_with_no_readable_event_replaces_nothing(factory):
    _load(factory, _csv(3), "GEDEvent_v25_1.csv")
    with pytest.raises(S.EmptyRelease):
        _load(factory, HEADER + b"\n", "GEDEvent_v26_1.csv")
    assert _rows(factory) == ([("ged", "25.1")], 3)


def test_the_status_counts_gaps_and_former_states_never_values(factory):
    data = _csv(2) + _csv(1, start=50, gw=265).split(b"\n", 1)[1] + _csv(1, start=60, gw=4242).split(b"\n", 1)[1]
    _load(factory, data, "GEDEvent_v26_1.csv")
    with factory() as s:
        g = S.status(s)["datasets"]["ged"]
    assert (g["events"], g["no_country"], g["former_state"], g["countries"]) == (4, 2, 1, 1)


# --------------------------------------------------------------------------- #
# The country codes
# --------------------------------------------------------------------------- #


def test_every_mapped_code_is_a_known_iso_country_and_former_states_map_to_nothing():
    from src.catalog.countries import to_iso2

    assert all(to_iso2(c) == c.lower() for c in GW_TO_ISO2.values()), [c for c in GW_TO_ISO2.values() if to_iso2(c) != c.lower()]
    # Two numbers per country only where Gleditsch and Ward's list has two (Germany 255/260, Serbia 340/345).
    from collections import Counter

    assert {c for c, n in Counter(GW_TO_ISO2.values()).items() if n > 1} == {"DE", "RS"}
    assert all(iso2_for(g, "2020-01-01") is None for g in FORMER_STATES) and iso2_for(None) is None and iso2_for(1) is None
    day = "2024-05-01"
    assert {iso2_for(g, day) for g in (2, 365, 490, 625, 626, 666, 369)} == {"US", "RU", "CD", "SD", "SS", "IL", "UA"}


def test_a_number_that_once_named_a_larger_state_maps_to_nothing_before_its_successor_began():
    # A 1990 event in Georgia carries 365 (the Soviet Union): it is not put on Russia's rail.
    assert iso2_for(365, "1990-04-09") is None and iso2_for(365, "1991-12-26") == "RU"
    assert iso2_for(345, "1991-06-27") is None and iso2_for(345, "1999-03-24") == "RS"
    assert iso2_for(530, "1992-01-01") is None and iso2_for(530, "1998-05-06") == "ET"
    assert iso2_for(365, None) is None, "no date: the larger state cannot be ruled out"


# --------------------------------------------------------------------------- #
# The fetch: fixed URLs, one host, named refusals
# --------------------------------------------------------------------------- #


class _Resp:
    def __init__(self, status=200, body=b"", ctype="application/zip"):
        self.status_code, self.content, self.headers = status, body, {"Content-Type": ctype} if ctype else {}


def _fake_get(monkeypatch, resp):
    from src.stats import fetch as SF

    seen = []
    monkeypatch.setattr(SF, "_bounded_get", lambda session, url, max_chars: seen.append(url) or resp)
    return seen


def test_the_release_urls_are_fixed_https_on_the_one_host_and_its_two_directories():
    from urllib.parse import urlparse

    for rel in F.RELEASES.values():
        u = urlparse(rel["url"])
        assert u.scheme == "https" and u.hostname == F.UCDP_HOST and u.path.startswith(F.UCDP_PATHS)
        assert R.release_of(u.path.rsplit("/", 1)[-1]) or u.path.endswith("-csv.zip")
    assert F.UCDP_HOSTS == ("ucdp.uu.se",)
    src = Path(F.__file__).read_text(encoding="utf-8")
    assert "ucdpapi" not in src.split('"""', 2)[2], "the token-gated API host is never contacted"


def test_a_fetch_reads_robots_first_and_asks_only_its_url(monkeypatch):
    order = []
    seen = _fake_get(monkeypatch, _Resp(body=b"PK\x03\x04", ctype="application/zip"))
    data, name = F.download("ged", session=object(), robots=lambda u: order.append(("robots", u)))
    assert order == [("robots", F.RELEASES["ged"]["url"])] and seen == [F.RELEASES["ged"]["url"]]
    assert name == "ged261-csv.zip" and data == b"PK\x03\x04"


@pytest.mark.parametrize("resp,reason", [
    (_Resp(404), "not_found"), (_Resp(500), "http_error"), (_Resp(403), "http_error"),
    (_Resp(body=b"<html>", ctype="text/html"), "wrong_content_type"),
])
def test_a_bad_answer_is_refused_by_name_and_nothing_else_is_tried(monkeypatch, resp, reason):
    seen = _fake_get(monkeypatch, resp)
    with pytest.raises(F.FetchRefused) as exc:
        F.download("ged", session=object(), robots=lambda u: None)
    assert exc.value.reason == reason and F.failure_reason(exc.value) == reason
    assert "text/html" not in str(exc.value), "no byte of the server's answer is echoed"
    assert len(seen) == 1


def test_robots_refusals_fail_closed_before_the_file_is_asked_for(monkeypatch):
    from src.ingest import RobotsDisallowed, RobotsUnavailable

    seen = _fake_get(monkeypatch, _Resp())
    for exc, reason in ((RobotsDisallowed("no"), "robots_disallowed"), (RobotsUnavailable("?"), "robots_unreadable")):
        def robots(_u, exc=exc):
            raise exc
        with pytest.raises(F.FetchRefused) as got:
            F.download("candidate", session=object(), robots=robots)
        assert got.value.reason == reason
    assert seen == []


def test_airplane_mode_refuses_before_robots_or_the_file(monkeypatch):
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    seen = _fake_get(monkeypatch, _Resp())
    monkeypatch.setattr(F, "kill_switch_active", lambda: True)
    with pytest.raises(RuntimeError, match=NETWORK_REFUSED):
        F.download("ged", session=object(), robots=lambda u: seen.append("robots"))
    assert seen == []


# --------------------------------------------------------------------------- #
# The API: consent, airplane mode, the offline import
# --------------------------------------------------------------------------- #


@pytest.fixture()
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api import conflict as api

    started = []
    monkeypatch.setattr(api._LOAD_JOB, "start", lambda **kw: started.append(kw) or {"state": "running"})
    monkeypatch.setattr(api._LOAD_JOB, "status", lambda: {"state": "idle"})
    app = FastAPI()
    app.include_router(api.router)
    c = TestClient(app)
    c.started = started
    return c


def test_the_fetch_needs_consent_and_names_airplane_mode(client, monkeypatch):
    import src.ingest as ingest

    monkeypatch.setattr(ingest, "kill_switch_active", lambda: False)
    assert client.post("/api/conflict/fetch", json={"dataset": "ged"}).status_code == 400
    assert client.post("/api/conflict/fetch", json={"dataset": "acled", "consent": True}).status_code == 422
    assert client.started == []
    # R1098: the consent names what is held; a request that does not, or names it in another shape, is refused.
    assert client.post("/api/conflict/fetch", json={"dataset": "ged", "consent": True}).status_code == 422
    assert client.post("/api/conflict/fetch", json={"dataset": "ged", "consent": True, "held": "26.1"}).status_code == 422
    assert client.started == []
    assert client.post("/api/conflict/fetch", json={"dataset": "ged", "consent": True, "held": "none"}).json()["started"] is True
    assert client.started == [{"origin": "fetch", "dataset": "ged", "held": {"ged": "none"}}]
    monkeypatch.setattr(ingest, "kill_switch_active", lambda: True)
    r = client.post("/api/conflict/fetch", json={"dataset": "ged", "consent": True, "held": "none"})
    assert r.status_code == 409 and "airplane" in r.text.lower()


def test_the_offline_import_works_in_airplane_mode_and_checks_the_file(client, monkeypatch):
    import src.ingest as ingest
    from src.api import conflict as api

    monkeypatch.setattr(ingest, "kill_switch_active", lambda: True)
    assert client.post("/api/conflict/import?name=GEDEvent_v26_0_10.csv", content=_csv(2),
                       headers={"Content-Type": "application/octet-stream"}).status_code == 422, "the confirm's held releases"
    r = client.post("/api/conflict/import?name=GEDEvent_v26_0_10.csv&ged=26.1:300&candidate=none", content=_csv(2),
                    headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200 and r.json()["dataset"] == "candidate" and r.json()["version"] == "26.0.10"
    assert client.started[-1]["origin"] == "file" and api._PENDING
    assert client.started[-1]["held"] == {"ged": "26.1:300", "candidate": "none"}
    octet = {"Content-Type": "application/octet-stream"}
    bad = client.post("/api/conflict/import?name=page.html&ged=none&candidate=none", content=b"<html></html>", headers=octet)
    assert bad.status_code == 422 and "HTML" in bad.json()["detail"]
    # The cross-site types a browser sends without a preflight (and no type at all) are never read (R315).
    for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None):
        h = {"Content-Type": ctype} if ctype else {}
        assert client.post("/api/conflict/import?name=GEDEvent_v26_1.csv", content=_csv(2), headers=h).status_code == 415
    monkeypatch.setattr(R, "MAX_FILE_BYTES", 10)
    assert client.post("/api/conflict/import?name=GEDEvent_v26_1.csv&ged=none&candidate=none", content=_csv(2), headers=octet).status_code == 413


def test_the_load_worker_imports_a_file_end_to_end(factory, monkeypatch):
    import src.database.session as sess
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    api._PENDING.clear()
    api._PENDING["t"] = (_zip("GEDEvent_v26_1.csv", _csv(4)), "x.zip")

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    import src.monitoring.kpi as K

    recorded = []
    monkeypatch.setattr(K, "record_conflict_load", lambda rec: recorded.append(rec))
    out = api._load_worker(Ctx(), origin="file", ticket="t", held={"ged": "none", "candidate": "none"})
    assert out["state"] == "loaded" and out["events"] == 4 and api.last_outcome()["ok"] is True
    assert not api._PENDING
    # K13 (row 1151): what the load did, as fixed tokens and counts.
    assert [(r["dataset"], r["ok"], r["state"], r["version"], r["events"], r["origin"]) for r in recorded] == [
        ("ged", True, "loaded", "26.1", 4, "file")]
    api._PENDING["u"] = (b"not a release", "x.csv")
    with pytest.raises(Exception):  # noqa: B017 - the refusal's own type is tested elsewhere
        api._load_worker(Ctx(), origin="file", ticket="u", held={"ged": "none", "candidate": "none"})
    assert recorded[-1]["ok"] is False and recorded[-1]["reason"] in F.FAILURE_REASONS


def test_a_fetch_of_another_version_than_asked_is_refused(factory, monkeypatch):
    import src.database.session as sess
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    monkeypatch.setattr(F, "download", lambda ds: (_zip("GEDEvent_v25_1.csv", _csv(2)), "ged261-csv.zip"))

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    with pytest.raises(F.FetchRefused, match="not ged 26.1"):
        api._load_worker(Ctx(), origin="fetch", dataset="ged", held={"ged": "none"})
    assert api.last_outcome()["reason"] == "wrong_version"
    assert _rows(factory) == ([], 0)


def test_no_composite_score_rides_in_the_status(factory):
    _load(factory, _csv(2), "GEDEvent_v26_1.csv")
    with factory() as s:
        blob = json.dumps(S.status(s))
    for word in ("score", "rating", "ranking", "intensity"):
        assert f'"{word}' not in blob


# --------------------------------------------------------------------------- #
# Backup and restore: one live release per dataset, local wins, the licence written from the release
# --------------------------------------------------------------------------- #

_META = {"artifact_kind": "oo-backup-2", "origin_fingerprint": "test", "app_version": "0.8.0", "alembic_rev": "head", "manifest": None}


def _corpus(path: Path):
    from src.database.models import Base

    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)


def test_a_restore_carries_a_release_this_library_lacks_and_keeps_its_own_otherwise(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(4), "GEDEvent_v26_1.csv")
    _load(_corpus(inc), _csv(2, start=500), "GEDEvent_v26_0_10.csv")
    with _corpus(inc)() as s:  # a load the other library never finished: never carried
        s.add(ConflictEvent(dataset="ged", version="27.1", event_id=1))
        s.execute(text("UPDATE conflict_datasets SET attribution = 'forged' WHERE dataset = 'ged'"))
        s.commit()
    _load(_corpus(live), _csv(3, start=900), "GEDEvent_v26_0_9.csv")  # this library's own Candidate release
    results, batch = merge_corpus(inc, live, _META)
    r = results["conflict_events"]
    assert (r["new"], r["conflict"]) == (4, 2) and r["conflicts"] == [
        {"dataset": "candidate", "incoming_version": "26.0.10", "local_version": "26.0.9"}]
    f = _corpus(live)
    assert _rows(f, "ged") == ([("ged", "26.1")], 4)
    assert _rows(f, "candidate") == ([("candidate", "26.0.9")], 3), "the local release stays"
    with f() as s:
        ged = s.get(ConflictDataset, "ged")
        assert ged.events == 4 and ged.attribution == S.attribution("ged", "26.1")
        tracked = s.execute(text("SELECT COUNT(*) FROM merged_rows WHERE batch_id=:b AND table_name LIKE 'conflict_%'"),
                            {"b": batch}).scalar()
    assert tracked == 5
    again, _ = merge_corpus(inc, live, _META)
    assert (again["conflict_events"]["new"], again["conflict_events"]["duplicate"]) == (0, 4)


def test_a_backup_from_before_the_tables_existed_merges_cleanly(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(live), _csv(2), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("DROP TABLE conflict_events"))
        s.execute(text("DROP TABLE conflict_datasets"))
        s.commit()
    results, _ = merge_corpus(inc, live, _META)
    assert results["conflict_events"]["new"] == 0
    assert _rows(_corpus(live)) == ([("ged", "26.1")], 2)


def test_a_forged_incoming_release_name_is_not_carried(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(2), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET version = '26.1'' OR 1=1 --'"))
        s.execute(text("UPDATE conflict_events SET version = '26.1'' OR 1=1 --'"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert results["conflict_events"]["new"] == 0 and results["conflict_events"]["deferred"] == 1
    assert _rows(_corpus(live)) == ([], 0)


@pytest.mark.parametrize("ds,name,forged", [
    ("candidate", "GEDEvent_v26_0_10.csv", "26.1"),  # would outrank every real Candidate release of 2026
    ("ged", "GEDEvent_v26_1.csv", "26.0.10"),
])
def test_a_backup_pairing_a_dataset_with_the_other_ones_version_shape_is_not_carried(tmp_path, ds, name, forged):
    """Read of c02acf7c9: GED is yy.1 and Candidate yy.0.m, as a load pairs them; a backup pairing them the other way
    would become the live release and lock out every real one that year, so it is refused and counted."""
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(2), name)
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET version = :v"), {"v": forged})
        s.execute(text("UPDATE conflict_events SET version = :v"), {"v": forged})
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert results["conflict_events"]["new"] == 0 and results["conflict_events"]["deferred"] == 1
    assert _rows(_corpus(live), ds) == ([], 0)
    # A real release of that dataset still loads afterwards.
    assert _load(_corpus(live), _csv(2, start=700), name)["state"] == "loaded"


# --------------------------------------------------------------------------- #
# Findings of the PR #2724 reads: hostile files, redirects, older releases, forged backups
# --------------------------------------------------------------------------- #


def _patched_zip(data: bytes, *, flag: int | None = None, method: int | None = None) -> bytes:
    """``data`` with the one member's flag bits or compression method rewritten in both headers."""
    b = bytearray(data)
    for sig, flag_at, method_at in ((b"PK\x03\x04", 6, 8), (b"PK\x01\x02", 8, 10)):
        at = b.find(sig)
        if flag is not None:
            b[at + flag_at:at + flag_at + 2] = flag.to_bytes(2, "little")
        if method is not None:
            b[at + method_at:at + method_at + 2] = method.to_bytes(2, "little")
    return bytes(b)


@pytest.mark.parametrize("mangle", ["encrypted", "method", "deflate"])
def test_an_unreadable_zip_member_is_refused_by_name_never_a_crash(mangle):
    good = _zip("GEDEvent_v26_1.csv", _csv(50))
    if mangle == "encrypted":
        bad = _patched_zip(good, flag=1)
    elif mangle == "method":
        bad = _patched_zip(good, method=99)
    else:  # one byte of the compressed stream flipped, right after the local header and its name
        b = bytearray(good)
        b[30 + len("GEDEvent_v26_1.csv") + 2] ^= 0xFF
        bad = bytes(b)
    with pytest.raises(R.ReleaseRefused) as got:
        rel = R.check_release(bad)
        with rel.open() as s:  # a stream damaged past its header fails on the read, still by name
            while s.read(65536):
                pass
    assert got.value.reason == "not_a_release"


def test_a_zip_listing_many_entries_is_refused_before_its_directory_is_built():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("GEDEvent_v26_1.csv", _csv(2))
        for i in range(20):
            z.writestr(f"d{i}/", b"")
    with pytest.raises(R.ReleaseRefused, match="more entries"):
        R.check_release(buf.getvalue())


def test_a_line_longer_than_any_release_line_is_refused_while_reading(monkeypatch):
    monkeypatch.setattr(R, "MAX_LINE_BYTES", 4096)
    data = HEADER + b"\n" + _csv(3).split(b"\n", 1)[1] * 20 + b"," * 10_000 + b"\n"
    with pytest.raises(R.ReleaseRefused, match="longer than") as got:
        rel = R.check_release(data, "GEDEvent_v26_1.csv")
        with rel.open() as s:
            list(parse_ged_csv(s, dataset=rel.dataset, version=rel.version))
    assert F.failure_reason(got.value) == "not_a_release"


def test_a_release_of_more_events_than_any_ucdp_release_is_refused(factory, monkeypatch):
    monkeypatch.setattr(S, "MAX_EVENTS", 3)
    with pytest.raises(R.ReleaseRefused) as got:
        _load(factory, _csv(5), "GEDEvent_v26_1.csv")
    assert got.value.reason == "too_large" and _rows(factory) == ([], 0)


def test_the_ratio_refusal_is_not_reported_as_a_large_file():
    assert F.failure_reason(R.ReleaseRefused("claims far more than its compressed size")) == "not_a_release"
    assert F.failure_reason(R.ReleaseRefused("x", "too_large")) == "too_large"


def test_an_import_failing_in_airplane_mode_is_not_blamed_on_airplane_mode(monkeypatch):
    import src.conflict.fetch as fetch_mod

    monkeypatch.setattr(fetch_mod, "kill_switch_active", lambda: True)
    assert F.failure_reason(zipfile.BadZipFile("Bad CRC-32")) == "other"
    assert F.failure_reason(MemoryError()) == "other"
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    assert F.failure_reason(RuntimeError(NETWORK_REFUSED)) == "kill_switch"


def test_a_redirect_even_on_the_same_host_is_refused(monkeypatch):
    resp = _Resp(body=b"PK\x03\x04", ctype="text/csv")
    resp.url = "https://ucdp.uu.se/downloads/candidateged/GEDEvent_v26_0_9.csv"
    _fake_get(monkeypatch, resp)
    with pytest.raises(F.FetchRefused) as got:
        F.download("candidate", session=object(), robots=lambda u: None)
    assert got.value.reason == "redirected"
    resp.url = F.RELEASES["candidate"]["url"]
    assert F.download("candidate", session=object(), robots=lambda u: None)[1] == "GEDEvent_v26_0_10.csv"


def test_an_older_release_never_replaces_a_newer_one(factory):
    _load(factory, _csv(3), "GEDEvent_v26_0_11.csv")
    got = _load(factory, _csv(2, start=50), "GEDEvent_v26_0_10.csv")
    assert got["state"] == "older_than_held" and got["held_version"] == "26.0.11"
    assert _rows(factory) == ([("candidate", "26.0.11")], 3)
    assert S.version_key("26.0.10") > S.version_key("26.0.9") and S.version_key("26.1") > S.version_key("26.0.12")


def test_a_pointer_with_no_rows_behind_it_is_loaded_again(factory):
    with factory() as s:
        s.add(ConflictDataset(dataset="ged", version="26.1", origin="file", events=0, attribution="x"))
        s.commit()
    got = _load(factory, _csv(2), "GEDEvent_v26_1.csv")
    assert got["state"] == "loaded" and _rows(factory) == ([("ged", "26.1")], 2)


def test_a_restore_checks_what_it_carries(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(4), "GEDEvent_v26_1.csv")
    _load(_corpus(inc), _csv(2, start=500), "GEDEvent_v26_0_10.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET loaded_at = 'garbage', tally_json = '[1]' WHERE dataset = 'ged'"))
        # One event a load would never write (an impossible latitude, a negative toll): not carried, not counted.
        s.execute(text("UPDATE conflict_events SET latitude = 999 WHERE dataset = 'ged' AND event_id = 1"))
        s.execute(text("UPDATE conflict_events SET deaths_best = -5 WHERE dataset = 'ged' AND event_id = 2"))
        s.execute(text("DELETE FROM conflict_events WHERE dataset = 'candidate'"))  # a pointer with no rows behind it
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    r = results["conflict_events"]
    assert r["new"] == 2 and r["deferred"] == 3, "two events out of bounds (counted, named) and the empty pointer"
    f = _corpus(live)
    with f() as s:
        ged = s.get(ConflictDataset, "ged")
        assert (ged.events, ged.loaded_at, ged.tally_json) == (2, None, None)
        assert s.get(ConflictDataset, "candidate") is None
        assert S.status(s)["datasets"]["ged"]["events"] == 2, "the dataset row reads back"


def test_a_zip_whose_directory_is_larger_than_its_declared_count_says_is_refused_first():
    good = bytearray(_zip("GEDEvent_v26_1.csv", _csv(2)))
    at = good.rfind(b"PK\x05\x06")
    good[at + 12:at + 16] = (R.MAX_ZIP_DIRECTORY_BYTES + 1).to_bytes(4, "little")  # the size Python's reader walks by
    with pytest.raises(R.ReleaseRefused, match="directory"):
        R.check_release(bytes(good))


@pytest.mark.parametrize("body", [
    b"1," + b'"\n",' * 5000 + b"\n",  # every physical line short, one record of thousands of cells
    b'1,a"b,' + b'"\nx",' * 5000 + b"z\n",  # a literal quote mid-cell first: csv's own quoting rules, not a count of quotes
])
def test_a_record_kept_short_per_line_by_quoted_line_breaks_is_still_bounded(monkeypatch, body):
    from src.conflict import ucdp as U

    monkeypatch.setattr(U, "MAX_RECORD_CHARS", 4096)
    data = HEADER + b"\n" + _csv(2).split(b"\n", 1)[1] + body
    rel = R.check_release(data, "GEDEvent_v26_1.csv")
    with pytest.raises(U.UcdpFormatError, match="record is longer"), rel.open() as s:
        list(parse_ged_csv(s, dataset=rel.dataset, version=rel.version))
    # Quoted cells with line breaks and doubled quotes inside a normal release are read as before.
    ok = R.check_release(_csv(3).replace(b"Khartoum", b'"Khar\ntoum ""old"""', 1), "GEDEvent_v26_1.csv")
    with ok.open() as s:
        got = list(parse_ged_csv(s, dataset=ok.dataset, version=ok.version))
    assert len(got) == 3 and got[0].where_description == 'Khar\ntoum "old"'


def test_a_release_named_for_years_ahead_is_not_a_release():
    assert R.release_of("GEDEvent_v99_1.csv") is None and R.release_of(f"GEDEvent_v{R._latest_year():02d}_1.csv")


def test_the_session_follows_no_redirect_at_all():
    assert F._session().max_redirects == 0


def test_refusals_by_the_kill_switch_are_named_wherever_they_come_from(monkeypatch):
    import requests

    import src.conflict.fetch as fetch_mod
    from src.ingest.fetch_verdict import KILL_SWITCH_REFUSAL
    from src.safety.fetcher import NetworkBlocked, RedirectRefused

    assert F.failure_reason(NetworkBlocked(KILL_SWITCH_REFUSAL)) == "kill_switch"
    assert F.failure_reason(RedirectRefused("too many redirects")) == "redirected"
    wrapped = requests.exceptions.ConnectionError("Failed to establish a new connection: airplane mode is engaged")
    monkeypatch.setattr(fetch_mod, "kill_switch_active", lambda: True)
    assert F.failure_reason(wrapped) == "kill_switch"
    monkeypatch.setattr(fetch_mod, "kill_switch_active", lambda: False)
    assert F.failure_reason(wrapped) == "network"
    assert F.failure_reason(RuntimeError("ucdp said: network refused: airplane mode is engaged")) == "other", "R298: start only"


def test_a_restore_checks_each_values_type_and_the_load_time_shape(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(4), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET loaded_at = '20260101' WHERE dataset = 'ged'"))
        s.execute(text("UPDATE conflict_events SET deaths_best = 'abc' WHERE event_id = 1"))
        s.execute(text("UPDATE conflict_events SET date_start = x'ff00ff' WHERE event_id = 2"))
        s.execute(text("UPDATE conflict_events SET event_id = 'x3' WHERE event_id = 3"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert results["conflict_events"]["new"] == 1
    with _corpus(live)() as s:
        assert s.get(ConflictDataset, "ged").loaded_at is None
        assert S.status(s)["datasets"]["ged"]["events"] == 1


def test_an_import_whose_release_is_too_large_answers_413(client):
    big = bytearray(_zip("GEDEvent_v26_1.csv", _csv(2)))
    for sig, at_size in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        at = big.find(sig)
        big[at + at_size:at + at_size + 4] = (R.MAX_CSV_BYTES + 1).to_bytes(4, "little")
    r = client.post("/api/conflict/import?name=x.zip&ged=none&candidate=none", content=bytes(big), headers={"Content-Type": "application/zip"})
    assert r.status_code == 413


def test_reloading_the_version_an_empty_pointer_named_replaces_nothing(factory):
    with factory() as s:
        s.add(ConflictDataset(dataset="ged", version="26.1", origin="file", events=5, attribution="x"))
        s.commit()
    got = _load(factory, _csv(2), "GEDEvent_v26_1.csv")
    assert (got["replaced_version"], got["replaced_events"]) == (None, None)


def test_a_restore_derives_the_country_code_again_and_refuses_what_a_load_never_writes(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(6), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_events SET iso2 = 'ZZ' WHERE event_id = 1"))  # a forged code: derived again
        s.execute(text("UPDATE conflict_events SET conflict_name = 'a' || char(0) || 'b' WHERE event_id = 2"))
        s.execute(text("UPDATE conflict_events SET violence_type = 99 WHERE event_id = 3"))
        s.execute(text("UPDATE conflict_events SET date_start = '2026-99-99' WHERE event_id = 4"))
        s.execute(text("UPDATE conflict_events SET number_of_sources = -1 WHERE event_id = 5"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    r = results["conflict_events"]
    assert (r["new"], r["deferred"]) == (2, 4) and "not carried" in r["note"]
    with _corpus(live)() as s:
        codes = dict(s.execute(text("SELECT event_id, iso2 FROM conflict_events")).all())
    assert codes == {1: "SD", 6: "SD"}


def test_a_restored_release_from_years_ahead_is_not_carried(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(2), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET version = '99.1'"))
        s.execute(text("UPDATE conflict_events SET version = '99.1'"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert results["conflict_events"]["deferred"] == 1 and _rows(_corpus(live)) == ([], 0)


def test_an_ssrf_refusal_is_a_network_failure_and_an_import_never_the_switchs(monkeypatch):
    import src.conflict.fetch as fetch_mod
    from src.safety.fetcher import ConnectTargetRefused

    monkeypatch.setattr(fetch_mod, "kill_switch_active", lambda: False)
    assert F.failure_reason(ConnectTargetRefused("private address")) == "network"
    monkeypatch.setattr(fetch_mod, "kill_switch_active", lambda: True)
    assert F.failure_reason(OSError("disk"), "file") == "other"


def test_a_restore_survives_text_that_is_not_utf8_and_a_dataset_listed_twice(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(4), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_events SET conflict_name = CAST(x'61ff62' AS TEXT) WHERE event_id = 1"))
        s.execute(text("UPDATE conflict_events SET date_start = '0000-01-01' WHERE event_id = 2"))
        s.execute(text("UPDATE conflict_events SET longitude = NULL WHERE event_id = 3"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert (results["conflict_events"]["new"], results["conflict_events"]["deferred"]) == (1, 3)
    with _corpus(live)() as s:
        assert [e.event_id for e in s.query(ConflictEvent).all()] == [4]

    inc2, live2 = tmp_path / "inc2.db", tmp_path / "live2.db"
    _load(_corpus(inc2), _csv(2), "GEDEvent_v26_1.csv")
    with _corpus(inc2)() as s:  # a forged table without its key, and an origin that is not UTF-8
        s.execute(text("CREATE TABLE cd2 AS SELECT * FROM conflict_datasets"))
        s.execute(text("INSERT INTO cd2 SELECT * FROM conflict_datasets"))
        s.execute(text("UPDATE cd2 SET origin = CAST(x'ff' AS TEXT)"))
        s.execute(text("DROP TABLE conflict_datasets"))
        s.execute(text("ALTER TABLE cd2 RENAME TO conflict_datasets"))
        s.commit()
    _corpus(live2)
    results, _ = merge_corpus(inc2, live2, _META)
    assert results["conflict_events"]["new"] == 2 and results["conflict_events"]["deferred"] == 1


def test_a_nul_in_a_cell_is_never_stored():
    assert S._cut("a\x00b", 10) == "ab"  # every text a load writes passes through _cut


def test_a_forged_expression_index_cannot_carry_a_row_past_the_restore_filter(tmp_path):
    """The staged file's indexes are never read for the incoming events: SQLite may take an indexed expression's value from
    the index instead of computing it, so a backup that stored ``oo_utf8(...) = 1`` in an index would otherwise pass."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    con = sqlite3.connect(inc)
    con.create_function("oo_utf8", 1, lambda v: 1, deterministic=True)  # the forger's own, always yes
    con.execute("CREATE INDEX zz ON conflict_events(dataset, version, event_id, oo_utf8(CAST(conflict_name AS BLOB)))")
    con.execute("UPDATE conflict_events SET conflict_name = CAST(x'61ff62' AS TEXT) WHERE event_id = 1")
    con.commit()
    con.close()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert (results["conflict_events"]["new"], results["conflict_events"]["deferred"]) == (2, 1)
    with _corpus(live)() as s:
        assert sorted(e.event_id for e in s.query(ConflictEvent).all()) == [2, 3]


def test_the_utf8_check_judges_only_bytes():
    from src.backup.merge import _is_utf8_text

    assert _is_utf8_text(None) == 1 and _is_utf8_text("é".encode()) == 1
    assert _is_utf8_text(b"a\xffb") == 0
    for other in (10**10, -1, 1.5, "text"):  # only a staged schema's own expression could pass these
        assert _is_utf8_text(other) == 0


def test_a_restored_tally_is_only_the_counts_a_load_writes():
    from src.backup.merge import _tally_or_none
    from src.conflict.ucdp import MAX_COUNT

    good = json.dumps(ParseTally(rows=3, events=2).as_dict())
    assert _tally_or_none(good) == good
    assert _tally_or_none(json.dumps({"rows": 3, "planted": 1})) is None
    assert _tally_or_none(json.dumps({"rows": MAX_COUNT + 1})) is None
    assert _tally_or_none('{"rows": ' + "9" * 4000 + "}") is None
    assert _tally_or_none(json.dumps({"rows": -1})) is None and _tally_or_none("[]") is None


def test_stop_is_heard_while_reading_rows_that_never_become_events():
    from src.conflict import ucdp

    body = HEADER + b"\n" + b"x\n" * (ucdp.STOP_CHECK_ROWS * 3)
    asked = []

    def stopping():
        asked.append(1)
        return True

    tally = ParseTally()
    with pytest.raises(InterruptedError):
        list(parse_ged_csv(io.BytesIO(body), dataset="ged", version="26.1", tally=tally, stopping=stopping))
    assert len(asked) == 1 and tally.rows == ucdp.STOP_CHECK_ROWS - 1


def test_a_forged_column_collation_cannot_widen_the_restore_filter(tmp_path):
    """A staged column declared NOCASE or RTRIM would make "=" match what a load never writes; every comparison is binary."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    con = sqlite3.connect(inc)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'conflict_events'").fetchone()[0]
    forged = sql.replace("dataset VARCHAR(16)", "dataset VARCHAR(16) COLLATE NOCASE").replace(
        "date_start VARCHAR(10)", "date_start VARCHAR(10) COLLATE RTRIM")
    assert forged != sql and "COLLATE NOCASE" in forged and "COLLATE RTRIM" in forged
    con.execute("ALTER TABLE conflict_events RENAME TO ce_old")
    con.execute(forged)
    con.execute("INSERT INTO conflict_events SELECT * FROM ce_old")
    con.execute("DROP TABLE ce_old")
    con.execute("UPDATE conflict_events SET dataset = 'GED' WHERE event_id = 1")
    con.execute("UPDATE conflict_events SET date_start = date_start || '          ' WHERE event_id = 2")
    con.commit()
    con.close()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    # The padded date is counted as not carried; the "GED" row belongs to no release this backup names, like any leftover.
    assert (results["conflict_events"]["new"], results["conflict_events"]["deferred"]) == (1, 1)
    with _corpus(live)() as s:
        assert [(e.dataset, e.event_id) for e in s.query(ConflictEvent).all()] == [("ged", 3)]
        assert s.get(ConflictDataset, "ged").events == 1


def test_a_forged_id_column_the_windows_never_reach_leaves_no_empty_pointer(tmp_path):
    """Every id NULL (a staged table whose id is no rowid): nothing is inserted, so no dataset row claims a release."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    con = sqlite3.connect(inc)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'conflict_events'").fetchone()[0]
    # the id keeps an index of its own: a window key with none is refused before the merge (row 1195), whereas this
    # test is about the NULL ids the windows never reach
    forged = sql.replace("id INTEGER NOT NULL", "id INTEGER", 1).replace(
        "PRIMARY KEY (id)", "UNIQUE (dataset, version, event_id, id), UNIQUE (id)"
    )
    assert forged != sql
    con.execute("ALTER TABLE conflict_events RENAME TO ce_old")
    con.execute(forged)
    con.execute("INSERT INTO conflict_events SELECT * FROM ce_old")
    con.execute("DROP TABLE ce_old")
    con.execute("UPDATE conflict_events SET id = NULL")
    con.commit()
    con.close()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    assert (results["conflict_events"]["new"], results["conflict_events"]["deferred"]) == (0, 1)
    assert "none of whose 3 events" in results["conflict_events"]["note"]
    with _corpus(live)() as s:
        assert s.get(ConflictDataset, "ged") is None and s.query(ConflictEvent).count() == 0


def test_a_restore_onto_the_same_release_names_rows_it_did_not_count(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_events SET violence_type = 9 WHERE event_id = 1"))
        s.commit()
    _load(_corpus(live), _csv(3), "GEDEvent_v26_1.csv")
    r = merge_corpus(inc, live, _META)[0]["conflict_events"]
    assert (r["duplicate"], r["deferred"]) == (2, 1) and ": 1" in r["note"]


def test_a_backup_holding_conflict_events_carries_ucdps_licence_line():
    """R1087 (attribution and licence in exports): a backup whose tables hold conflict events names UCDP, CC BY 4.0."""
    from src.backup.attribution import attribution_dicts, signals_from_tables

    lines = [a for a in attribution_dicts(signals_from_tables({"conflict_events": 3})) if a["key"] == "ucdp"]
    assert lines and "CC BY 4.0" in lines[0]["text"] and lines[0]["because"] == "table:conflict_events"
    assert not [a for a in attribution_dicts(signals_from_tables({"conflict_events": 0})) if a["key"] == "ucdp"]


# --------------------------------------------------------------------------- row 1152 (R1098): removing a held release
def test_a_removal_takes_the_pointer_and_every_row_of_that_dataset_only(factory):
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    _load(factory, _csv(3, start=100), "GEDEvent_v26_0_10.csv")
    out = S.remove_release(factory, "ged", version="26.1", events=5)
    assert (out["state"], out["rows_removed"], out["rows_left"]) == ("removed", 5, 0)
    with factory() as s:
        assert s.get(ConflictDataset, "ged") is None and s.get(ConflictDataset, "candidate") is not None
    assert _rows(factory, "ged")[1] == 0 and _rows(factory, "candidate")[1] == 3


@pytest.mark.parametrize("version,events", [("25.1", 5), ("26.1", 4)])
def test_a_removal_of_a_release_that_moved_since_the_confirm_removes_nothing(factory, version, events):
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    out = S.remove_release(factory, "ged", version=version, events=events)
    assert (out["state"], out["held_version"], out["held_events"]) == ("moved", "26.1", 5)
    assert _rows(factory, "ged")[1] == 5
    nothing = S.remove_release(factory, "candidate", version="26.0.10", events=3)
    assert nothing["state"] == "moved" and nothing["held_version"] is None
    with pytest.raises(ValueError):
        S.remove_release(factory, "acled", version="26.1", events=5)


def test_a_stopped_removal_leaves_no_pointer_and_the_next_load_clears_what_is_left(factory, monkeypatch):
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    monkeypatch.setattr(S, "DELETE_BATCH", 2)
    calls = iter([False, True])
    out = S.remove_release(factory, "ged", version="26.1", events=5, stopping=lambda: next(calls, True))
    assert (out["state"], out["rows_removed"], out["rows_left"]) == ("removed", 2, 3)
    with factory() as s:
        assert s.get(ConflictDataset, "ged") is None
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(4, start=50)), "ged.zip")
    assert _rows(factory, "ged") == ([("ged", "26.1")], 4)


def test_the_removal_needs_the_persons_confirm_and_a_known_dataset(client):
    body = {"dataset": "ged", "version": "26.1", "events": 4}
    assert client.post("/api/conflict/remove", json=body).status_code == 400
    assert client.post("/api/conflict/remove", json={**body, "dataset": "acled", "confirm": True}).status_code == 422
    assert client.started == []
    assert client.post("/api/conflict/remove", json={**body, "confirm": True}).json()["started"] is True
    assert client.started == [{"origin": "remove", "dataset": "ged", "version": "26.1", "events": 4}]
    # A version not of UCDP's shape, a negative count, or a version without its count is refused before any job starts.
    for bad in ({"version": "../x"}, {"events": -1}, {"events": None}):
        assert client.post("/api/conflict/remove", json={**body, **bad, "confirm": True}).status_code == 422
    # With no version it asks only to clear the rows a stopped removal left.
    assert client.post("/api/conflict/remove", json={"dataset": "candidate", "confirm": True}).json()["started"] is True
    assert client.started[-1] == {"origin": "remove", "dataset": "candidate", "version": None, "events": None}


def test_the_removal_worker_records_the_persons_removal_for_k13(factory, monkeypatch):
    import src.database.session as sess
    import src.monitoring.kpi as K
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(4)), "ged.zip")

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    recorded = []
    monkeypatch.setattr(K, "record_conflict_load", lambda rec: recorded.append(rec))
    moved = api._load_worker(Ctx(), origin="remove", dataset="ged", version="26.1", events=3)
    # Nothing failed and nothing was removed: no past-failure line, and nothing recorded as removed.
    assert moved["state"] == "moved" and recorded == [] and api.last_outcome()["ok"] is True
    out = api._load_worker(Ctx(), origin="remove", dataset="ged", version="26.1", events=4)
    assert out["state"] == "removed" and api.last_outcome()["origin"] == "remove"
    assert [(r["dataset"], r["ok"], r["state"], r["origin"]) for r in recorded] == [("ged", True, "removed", "remove")]


def test_a_removal_stops_clearing_rows_once_a_release_is_held_again(factory, monkeypatch):
    # A restore swap (or a load) putting a release back meanwhile keeps its rows: each batch looks at the pointer again.
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    monkeypatch.setattr(S, "DELETE_BATCH", 2)
    with factory() as s:
        snapshot = {c.name: getattr(s.get(ConflictDataset, "ged"), c.name) for c in ConflictDataset.__table__.columns}
    seen = []

    def stopping():
        seen.append(1)
        if len(seen) == 2:  # after the first batch, the release comes back as a restore swap would bring it
            with factory() as s:
                s.add(ConflictDataset(**snapshot))
                s.commit()
        return False

    out = S.remove_release(factory, "ged", version="26.1", events=5, stopping=stopping)
    assert (out["state"], out["rows_removed"], out["held_version"]) == ("held_again", 2, "26.1")
    assert _rows(factory, "ged")[1] == 3, "the release held again keeps the rows it still has"


def test_a_sweep_that_fails_reports_it_and_the_release_stays_removed(factory, monkeypatch):
    from sqlalchemy.exc import OperationalError

    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    real = S.delete

    def failing(table):
        if table is S.EventRow:
            raise OperationalError("DELETE", {}, Exception("disk full"))
        return real(table)

    monkeypatch.setattr(S, "delete", failing)
    out = S.remove_release(factory, "ged", version="26.1", events=5)
    assert (out["state"], out["rows_removed"], out["rows_left"], out["sweep_failed"]) == ("removed", 0, 5, True)
    with factory() as s:
        assert S.status(s)["datasets"]["ged"] == {"held": False, "status": S.DATASETS["ged"], "unheld_rows": 5}


def test_clearing_leftovers_needs_no_release_held_and_removes_only_unheld_rows(factory, monkeypatch):
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    monkeypatch.setattr(S, "DELETE_BATCH", 2)
    S.remove_release(factory, "ged", version="26.1", events=5, stopping=iter([False, True]).__next__)
    assert S.unheld_rows(factory, "ged") == 3
    out = S.remove_release(factory, "ged", version=None, events=None)
    assert (out["state"], out["rows_removed"], out["rows_left"]) == ("cleared", 3, 0)
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(4)), "ged.zip")
    held = S.remove_release(factory, "ged", version=None, events=None)
    assert held["state"] == "moved" and _rows(factory, "ged")[1] == 4 and S.unheld_rows(factory, "ged") == 0


def test_the_panel_says_what_a_removal_did():
    import subprocess

    proc = subprocess.run(["node", str(Path(__file__).with_name("conflict_remove_node_test.js"))],
                          capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "conflict_remove_node_test: ok" in proc.stdout


def test_every_reason_a_restore_left_conflict_rows_behind_reaches_the_report(tmp_path):
    # Row 1186: two problems in one backup are both named; the last no longer overwrites the first.
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    _load(_corpus(inc), _csv(2, start=100), "GEDEvent_v26_0_10.csv")
    with _corpus(inc)() as s:
        s.execute(text("UPDATE conflict_datasets SET version = '99.9' WHERE dataset = 'candidate'"))
        s.execute(text("UPDATE conflict_events SET deaths_best = -1 WHERE dataset = 'ged' AND event_id = 1"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    d = results["conflict_events"]
    assert d["new"] == 2 and d["deferred"] == 2
    assert "not a UCDP GED or Candidate version" in d["note"], d["note"]
    assert "not carried (outside the bounds a load writes, or an id repeated): 1" in d["note"], d["note"]


# --------------------------------------------------------------------------- PR #2736 reads: replacement as confirmed (R1098)
def test_a_load_replaces_only_the_release_the_confirm_named(factory):
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")
    # The confirm named nothing held (an older page), but GED 26.1 is held: nothing is written or replaced.
    out = _load(factory, _csv(3, start=50), "GEDEvent_v26_0_10.csv", check_held=True, expect_held=None)
    assert out["state"] == "loaded", "Candidate is its own dataset: nothing of it was held"
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "ged.zip", check_held=True, expect_held=None)
    assert (out["state"], out["held_version"], out["held_events"]) == ("held_changed", "25.1", 5)
    assert _rows(factory, "ged") == ([("ged", "25.1")], 5)
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "ged.zip", check_held=True, expect_held=("25.1", 4))
    assert out["state"] == "held_changed" and _rows(factory, "ged") == ([("ged", "25.1")], 5)
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "ged.zip", check_held=True, expect_held=("25.1", 5))
    assert out["state"] == "loaded" and _rows(factory, "ged") == ([("ged", "26.1")], 2)


def test_a_release_that_changes_while_the_file_is_read_is_not_replaced(factory, monkeypatch):
    # The check runs again in the flip's own session: a restore or another load landing mid-read wins.
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")
    real = S._write

    def write_then_change(sf, rows):
        n = real(sf, rows)
        with sf() as s:
            s.get(ConflictDataset, "ged").events = 6
            s.commit()
        return n

    monkeypatch.setattr(S, "_write", write_then_change)
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "ged.zip", check_held=True, expect_held=("25.1", 5))
    assert (out["state"], out["held_events"]) == ("held_changed", 6)
    assert _rows(factory, "ged") == ([("ged", "25.1")], 5), "the rows this load wrote are gone; the held ones stay"


def test_the_load_worker_passes_the_confirmed_release_and_records_nothing_when_it_changed(factory, monkeypatch):
    import src.database.session as sess
    import src.monitoring.kpi as K
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    recorded = []
    monkeypatch.setattr(K, "record_conflict_load", lambda rec: recorded.append(rec))
    api._PENDING["t"] = (_zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "x.zip")
    out = api._load_worker(Ctx(), origin="file", dataset="ged", ticket="t", held={"ged": "none", "candidate": "none"})
    assert out["state"] == "held_changed" and recorded == [] and api.last_outcome()["ok"] is True
    api._PENDING["t"] = (_zip("GEDEvent_v26_1.csv", _csv(2, start=70)), "x.zip")
    out = api._load_worker(Ctx(), origin="file", dataset="ged", ticket="t", held={"ged": "25.1:5", "candidate": "none"})
    assert out["state"] == "loaded" and recorded[-1]["state"] == "loaded"


def test_a_removal_whose_last_count_fails_is_still_reported_as_a_removal(factory, monkeypatch):
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")

    def broken(*_a, **_k):
        raise RuntimeError("store busy")

    monkeypatch.setattr(S, "unheld_rows", broken)
    out = S.remove_release(factory, "ged", version="25.1", events=5)
    assert (out["state"], out["rows_left"]) == ("removed", None), "the count stays unknown"
    assert "sweep_failed" not in out and "state_unread" not in out, "the sweep finished and the pointer was read back"
    assert out["rows_left_unread"] is True


def test_a_removal_a_restore_undid_says_the_release_is_held_again(factory, monkeypatch):
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")
    with factory() as s:
        snapshot = {c.name: getattr(s.get(ConflictDataset, "ged"), c.name) for c in ConflictDataset.__table__.columns}

    def put_back():
        with factory() as s:
            if s.get(ConflictDataset, "ged") is None:
                s.add(ConflictDataset(**snapshot))
                s.commit()
        return False

    out = S.remove_release(factory, "ged", version="25.1", events=5, stopping=put_back)
    assert (out["state"], out["held_version"], out["held_events"]) == ("held_again", "25.1", 5)
    assert _rows(factory, "ged")[1] == 5


def test_a_forged_table_repeating_a_bad_row_writes_one_bounded_note(tmp_path):
    from sqlalchemy import text

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    f = _corpus(inc)
    with f() as s:
        s.execute(text("DROP TABLE conflict_datasets"))
        s.execute(text("CREATE TABLE conflict_datasets (dataset TEXT, version TEXT, origin TEXT, loaded_at TEXT, events INT,"
                       " tally_json TEXT, replaced_version TEXT, replaced_events INT, attribution TEXT)"))
        for _ in range(500):
            s.execute(text("INSERT INTO conflict_datasets (dataset, version) VALUES ('acled', '1')"))
        s.commit()
    _corpus(live)
    results, _ = merge_corpus(inc, live, _META)
    note = results["conflict_events"]["note"]
    assert "(x" in note and len(note) < 400, note


def test_the_dossiers_method_and_caveat_are_keyed_in_every_language():
    import json

    from src.entities import dossier

    loc = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
    for f in sorted(loc.glob("*.json")):
        keys = json.loads(f.read_text(encoding="utf-8"))
        for s in (dossier.METHOD, dossier.COUNTRY_METHOD, dossier.CAVEAT):
            assert s in keys, (f.name, s[:60])


def test_a_load_without_the_confirmed_release_is_refused_never_unchecked():
    from src.api import conflict as api

    with pytest.raises(ValueError):
        api._held_check(None, "ged")
    with pytest.raises(ValueError):
        api._held_check({"candidate": "none"}, "ged")
    assert api._held_check({"ged": "26.1:4"}, "ged") == {"check_held": True, "expect_held": ("26.1", 4)}


def test_no_conflict_job_starts_while_a_restore_is_being_applied(client, monkeypatch):
    import src.ingest as ingest
    from src.jobs import background as B

    monkeypatch.setattr(ingest, "kill_switch_active", lambda: False)
    B.hold_starts_for_restore()
    try:
        r = client.post("/api/conflict/fetch", json={"dataset": "ged", "consent": True, "held": "none"}).json()
        assert (r["started"], r["restore"]) == (False, True)
        r = client.post("/api/conflict/remove", json={"dataset": "ged", "version": "26.1", "events": 4, "confirm": True}).json()
        assert (r["started"], r["restore"]) == (False, True)
        assert client.started == []
    finally:
        B.release_restore_hold()


def test_the_flip_never_overwrites_a_pointer_written_after_it_was_read(factory, monkeypatch):
    # A pointer written between the flip's read and its write (a restore) wins: compare-and-swap, held_changed, rows cleaned.
    real = S._held_ref
    calls = {"n": 0}

    def sneaky(s, dataset):
        got = real(s, dataset)
        calls["n"] += 1
        if calls["n"] == 1:  # the flip's own read: a restore lands right after it
            with factory() as o:
                o.add(ConflictDataset(dataset="ged", version="25.1", origin="file", events=9, attribution="x"))
                o.commit()
        return got

    monkeypatch.setattr(S, "_held_ref", sneaky)
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(3)), "ged.zip")
    assert (out["state"], out["held_version"], out["held_events"]) == ("held_changed", "25.1", 9)
    assert _rows(factory, "ged") == ([], 0)
    with factory() as s:
        assert s.get(ConflictDataset, "ged").version == "25.1"


def test_a_failed_load_never_removes_the_rows_of_the_release_held_under_its_version(factory, monkeypatch):
    # A restore of the same version landing mid-load: the load's cleanup leaves the held release's rows alone.
    real = S._write
    state = {"n": 0}

    def write_then_restore_then_fail(sf, rows):
        state["n"] += 1
        if state["n"] == 1:
            n = real(sf, rows)
            with sf() as s:
                s.add(ConflictDataset(dataset="ged", version="26.1", origin="file", events=n, attribution="x"))
                s.commit()
            return n
        raise RuntimeError("disk full")

    monkeypatch.setattr(S, "_write", write_then_restore_then_fail)
    monkeypatch.setattr(S, "BATCH", 2)
    with pytest.raises(RuntimeError):
        _load(factory, _zip("GEDEvent_v26_1.csv", _csv(5)), "ged.zip")
    assert _rows(factory, "ged") == ([("ged", "26.1")], 2)


def test_a_removal_whose_state_cannot_be_read_back_says_so_and_is_still_recorded(factory, monkeypatch):
    import src.database.session as sess
    import src.monitoring.kpi as K
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    _load(factory, _zip("GEDEvent_v26_1.csv", _csv(4)), "ged.zip")
    real = S._held_ref

    def failing_after_the_delete(s, dataset):
        if s.get(ConflictDataset, dataset) is None:  # the read back, after the pointer's guarded DELETE
            raise RuntimeError("busy")
        return real(s, dataset)

    monkeypatch.setattr(S, "_held_ref", failing_after_the_delete)

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    recorded = []
    monkeypatch.setattr(K, "record_conflict_load", lambda rec: recorded.append(rec))
    out = api._load_worker(Ctx(), origin="remove", dataset="ged", version="26.1", events=4)
    assert out["state"] == "removed" and out["state_unread"] is True and "sweep_failed" not in out
    assert "rows_left_unread" not in out, "one cause, one note: the count is tried only when the pointer was read back"
    assert [(r["state"], r["origin"]) for r in recorded] == [("removed", "remove")], "the removal happened: it is recorded"


def test_the_flip_never_replaces_a_release_changed_after_it_was_read(factory, monkeypatch):
    # The guarded UPDATE path: an older release is held, and changes between the flip's read and its write.
    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(5)), "ged.zip")
    real = S._held_ref
    calls = {"n": 0}

    def sneaky(s, dataset):
        got = real(s, dataset)
        calls["n"] += 1
        if calls["n"] == 1:
            with factory() as o:
                o.get(ConflictDataset, "ged").events = 9
                o.commit()
        return got

    monkeypatch.setattr(S, "_held_ref", sneaky)
    out = _load(factory, _zip("GEDEvent_v26_1.csv", _csv(3, start=40)), "ged.zip")
    assert (out["state"], out["held_version"], out["held_events"]) == ("held_changed", "25.1", 9)
    assert _rows(factory, "ged") == ([("ged", "25.1")], 5)
    with factory() as s:
        assert (s.get(ConflictDataset, "ged").version, s.get(ConflictDataset, "ged").events) == ("25.1", 9)


def test_an_import_asked_during_a_restore_does_not_start_and_keeps_no_file(client, monkeypatch):
    from src.api import conflict as api
    from src.jobs import background as B

    api._PENDING.clear()
    B.hold_starts_for_restore()
    try:
        r = client.post("/api/conflict/import?name=GEDEvent_v26_1.csv&ged=none&candidate=none", content=_csv(2),
                        headers={"Content-Type": "application/octet-stream"}).json()
        assert (r["started"], r["restore"]) == (False, True) and "dataset" not in r and not api._PENDING
    finally:
        B.release_restore_hold()


def test_a_worker_asked_to_load_without_the_confirmed_release_refuses_before_any_download(monkeypatch):
    from src.api import conflict as api
    from src.conflict import fetch as F

    monkeypatch.setattr(F, "download", lambda ds: pytest.fail("downloaded"))

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    with pytest.raises(ValueError):
        api._load_worker(Ctx(), origin="fetch", dataset="ged")


def test_a_load_without_the_confirmed_release_is_refused_and_frees_its_upload(factory, monkeypatch):
    """Row 1205: the defensive refusal in the worker drops the pending bytes and notes the failure; nothing is recorded
    for K13, because nothing was read, loaded or removed."""
    import src.database.session as sess
    import src.monitoring.kpi as K
    from src.api import conflict as api

    monkeypatch.setattr(sess, "SessionLocal", factory)
    recorded = []
    monkeypatch.setattr(K, "record_conflict_load", lambda rec: recorded.append(rec))

    class Ctx:
        stopping = False

        def set_progress(self, **_kw):
            pass

    api._PENDING.clear()
    api._PENDING["t"] = (b"x", "x.zip")
    with pytest.raises(ValueError):
        api._load_worker(Ctx(), origin="file", dataset="ged", ticket="t", held=None)
    assert "t" not in api._PENDING and api.last_outcome()["ok"] is False and recorded == []
    assert _rows(factory) == ([], 0)


def test_a_sweep_given_no_row_count_stops_and_never_counts_minus_one(factory, monkeypatch):
    """Row 1205: a driver that answers rowcount -1 stops the sweep; the count stays what was seen, never -1 added."""
    from types import SimpleNamespace

    _load(factory, _zip("GEDEvent_v25_1.csv", _csv(3)), "ged.zip")
    with factory() as s:
        s.delete(s.get(ConflictDataset, "ged"))
        s.commit()
    calls = []

    def no_count(_t, value):
        calls.append(value)
        return SimpleNamespace(rowcount=-1)

    monkeypatch.setattr(S, "cast", no_count)
    assert S._sweep_unheld(factory, "ged", lambda: False) == (0, False)
    assert len(calls) == 1, "one batch, then the sweep stops"


def test_a_backup_whose_conflict_tables_differ_in_case_is_carried(tmp_path):
    """Row 1206: SQLite resolves table names ignoring ASCII case, so a table stored as Conflict_Events is read, not skipped."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    con = sqlite3.connect(inc)
    for name, cased in (("conflict_events", "Conflict_Events"), ("conflict_datasets", "CONFLICT_DATASETS")):
        con.execute(f"ALTER TABLE {name} RENAME TO tmp_{name}")  # SQLite refuses a rename that only changes case
        con.execute(f"ALTER TABLE tmp_{name} RENAME TO {cased}")
    assert {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= {"Conflict_Events", "CONFLICT_DATASETS"}
    con.commit()
    con.close()
    _corpus(live)
    out = merge_corpus(inc, live, _META)[0]
    r = out["conflict_events"]
    assert (r["new"], r.get("deferred", 0)) == (3, 0)
    # The same rows are never also reported as left behind.
    assert not {"Conflict_Events", "CONFLICT_DATASETS"} & set(out.get("_unmerged_tables", {}))
    assert _rows(_corpus(live)) == ([("ged", "26.1")], 3)


def test_a_differently_cased_table_another_handler_skips_is_still_reported(tmp_path):
    """Row 1206 delta: only the conflict tables are matched ignoring case; a cased table that its
    handler skips by exact name stays in the left-behind report, never dropped unreported."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _corpus(inc)
    con = sqlite3.connect(inc)
    con.execute(
        "INSERT INTO ipcc_predictions (spm_key, sentence_hash, sentence, decision, method_version, decided_at) "
        "VALUES ('A.1', 'h', 's', 'keep', 1, '2026-01-01 00:00:00')"
    )
    con.execute("ALTER TABLE ipcc_predictions RENAME TO tmp_ipcc")
    con.execute("ALTER TABLE tmp_ipcc RENAME TO IPCC_Predictions")
    con.commit()
    con.close()
    _corpus(live)
    out = merge_corpus(inc, live, _META)[0]
    carried = sqlite3.connect(live).execute("SELECT COUNT(*) FROM ipcc_predictions").fetchone()[0]
    assert carried == 1 or out.get("_unmerged_tables", {}).get("IPCC_Predictions") == 1


def test_a_backup_holding_only_one_conflict_table_is_named_not_skipped(tmp_path):
    """Row 1206: one of the two tables missing is never passed over in silence."""
    import sqlite3

    from src.backup.merge import merge_corpus

    inc, live = tmp_path / "inc.db", tmp_path / "live.db"
    _load(_corpus(inc), _csv(3), "GEDEvent_v26_1.csv")
    con = sqlite3.connect(inc)
    con.execute("DROP TABLE conflict_datasets")
    con.commit()
    con.close()
    _corpus(live)
    r = merge_corpus(inc, live, _META)[0]["conflict_events"]
    assert (r["new"], r["deferred"]) == (0, 1) and "only one of the two conflict tables" in r["note"]
    assert _rows(_corpus(live)) == ([], 0)
