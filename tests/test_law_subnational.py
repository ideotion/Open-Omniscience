"""Subnational law (row 1000, R1000; S07-03 S2 + S3): identity, the report's section, the board, the gate's list.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

R1000 (2026-12-10) confirmed Q903 at 0.7: US states, German Länder, Canadian provinces, Swiss cantons, Indian states.
The end-to-end tests run on the SYNTHETIC catalogue in ``tests/fixtures/law/synthetic/subnational/`` -- invented text,
hosts on the reserved ``.test`` TLD -- so they prove the path, never what a real portal serves.

WHAT THE NEGATIVE SPACE IS AIMED AT (each fails silently and reads correctly):

* two states' "Act 5 of 2020" merged into one law, or merged with the country's own Act 5;
* a subdivision code of ANOTHER country accepted and re-parented;
* a jurisdiction counted as verified because a lead names it;
* a document whose text was never stored counting as tracked;
* a withdrawn ISO code (India, 2023) dropping a document off the roster;
* a candidate in the subnational file becoming a catalogue row (and so a fetched host).
"""

from __future__ import annotations

import copy
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, LawDocument
from src.law import catalog as law_catalog
from src.law import subnational
from src.law.declared import declaration_problems, declared_of
from src.law.lane_models import LawDocumentMeta, LawIdentity
from src.law.model import (
    JURISDICTION_LEVELS,
    LawModelError,
    document_identity_for,
    ensure_identity,
    subdivision_for,
    subdivision_of,
)
from src.law.track import track_document
from src.versioned import store
from tests._app_engine import app_sqlite_engine

_ROOT = Path(__file__).resolve().parents[1]
_FIX = _ROOT / "tests" / "fixtures" / "law" / "synthetic" / "subnational"
_CATALOGUE = _FIX / "catalogue.yml"
_URLS = {
    "https://statutes.zzz.test/ka/2020/5": "ka.html",
    "https://statutes.zzz.test/tg/2020/5": "tg.html",
    "https://statutes.zzz.test/union/2020/5": "union.html",
    "https://statutes.zzz.test/rel/1": "rel.html",
}
_GATE = _ROOT / "docs" / "product" / "RELEASE_0.7_GATE.md"


# ---------------------------------------------------------------------------
# The model: the ONE place a subdivision identity is formed
# ---------------------------------------------------------------------------


def test_an_iso_code_of_the_documents_own_country_is_the_identity_and_its_parent_is_alpha3():
    sub = subdivision_for("de-by", jurisdiction_alpha3="deu")
    assert (sub.key, sub.scheme, sub.parent_alpha3, sub.is_fallback) == ("DE-BY", "iso3166-2", "DEU", False)


def test_the_osm_relation_is_the_fallback_and_says_so():
    sub = subdivision_for({"osm_relation": 62428}, jurisdiction_alpha3="DEU")
    assert (sub.key, sub.scheme, sub.is_fallback) == ("r62428", "osm-relation", True)


@pytest.mark.parametrize(
    "value, juris",
    [
        ("AT-9", "DEU"),  # another country's code: refused, never re-parented
        ("DE-BY", "INT"),  # an international instrument has no subdivision
        ("DE-BY", "EUU"),
        ("Bavaria", "DEU"),
        ("DE_BY", "DEU"),
        ({"osm_relation": 0}, "DEU"),
        ({"osm_relation": True}, "DEU"),
        ({"osm_relation": "62428"}, "DEU"),  # a string is not coerced (YAML quoting would change the key)
        ({"osm_relation": 1, "name": "x"}, "DEU"),
        (["DE-BY"], "DEU"),
    ],
)
def test_a_malformed_or_foreign_subdivision_is_refused(value, juris):
    with pytest.raises(LawModelError):
        subdivision_for(value, jurisdiction_alpha3=juris)


def test_the_subdivision_is_folded_into_the_identity_and_a_national_identity_is_unchanged():
    national = document_identity_for("act-number", jurisdiction_alpha3="IND", value="2020/5")
    assert national == ("act-number", "IND", "2020/5")
    ka = document_identity_for("act-number", jurisdiction_alpha3="IND", value="2020/5", subdivision="IN-KA")
    ts = document_identity_for("act-number", jurisdiction_alpha3="IND", value="2020/5", subdivision="IN-TS")
    assert ka == ("act-number", "IND", "in-ka/2020/5")
    assert len({national, ka, ts}) == 3


def test_subnational_is_a_level_and_it_comes_with_a_subdivision_or_not_at_all(lane):
    assert "subnational" in JURISDICTION_LEVELS
    with store.lane_session("law") as ls:
        with pytest.raises(LawModelError, match="needs a subdivision"):
            ensure_identity(ls, scheme="local", jurisdiction_alpha3="IND", value="x", doc_type=None,
                            jurisdiction_level="subnational")
        with pytest.raises(LawModelError, match="needs a subdivision"):
            ensure_identity(ls, scheme="local", jurisdiction_alpha3="IND", value="x", doc_type=None,
                            jurisdiction_level="national", subdivision="IN-KA")
        for refused in ("state", "provincial", "municipal"):
            with pytest.raises(LawModelError, match="R1000"):
                ensure_identity(ls, scheme="local", jurisdiction_alpha3="IND", value="x", doc_type=None,
                                jurisdiction_level=refused)
        row = ensure_identity(ls, scheme="act-number", jurisdiction_alpha3="IND", value="2020/5", doc_type=None,
                              jurisdiction_level="subnational", subdivision="IN-KA")
        sub = subdivision_of(row)
        assert (sub.key, sub.parent_alpha3) == ("IN-KA", "IND")
        rel = ensure_identity(ls, scheme="local", jurisdiction_alpha3="IND", value="u", doc_type=None,
                              jurisdiction_level="subnational", subdivision="r9")
        assert subdivision_of(rel).is_fallback


# ---------------------------------------------------------------------------
# The catalogue declaration
# ---------------------------------------------------------------------------


def test_a_declared_subdivision_is_read_and_a_foreign_one_makes_the_row_undeclared():
    row = {"jurisdiction": "de", "url": "https://x.zzz.test/1", "subdivision": "DE-BY"}
    assert declaration_problems(row) == []
    assert declared_of(row).subdivision.key == "DE-BY"
    bad = {**row, "subdivision": "AT-9"}
    problems = declaration_problems(bad)
    assert problems and "AT-9" in problems[0]
    assert declared_of(bad) is None  # never half-applied


def test_the_validator_refuses_a_source_naming_another_countrys_subdivision():
    spec = importlib.util.spec_from_file_location("validate_legal_catalog", _ROOT / "scripts" / "validate_legal_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    errors: list[str] = []
    mod._subdivisions_errors(errors, "s", {"country": "DEU", "subdivisions": ["DE-BY", "all"]})
    assert errors == []
    mod._subdivisions_errors(errors, "s", {"country": "DEU", "subdivisions": ["AT-9"]})
    mod._subdivisions_errors(errors, "s", {"country": "DEU", "subdivisions": []})
    mod._subdivisions_errors(errors, "s", {"country": "DEU", "subdivisions": [{"osm_relation": 1}]})
    mod._subdivisions_errors(errors, "s", {"country": "IND", "subdivisions": ["IN-OR"]})
    assert len(errors) == 4 and "list IN-OD" in errors[-1]


# ---------------------------------------------------------------------------
# The roster
# ---------------------------------------------------------------------------


def _roster() -> dict:
    return subnational.load_roster()


def test_the_roster_holds_option_bs_five_families_with_their_iso_counts():
    roster = _roster()
    counts = {f["id"]: len(f["members"]) for f in roster["families"]}
    assert counts == {"us-states": 50, "de-laender": 16, "ca-provinces": 10, "ch-cantons": 26, "in-states": 28}
    assert subnational.roster_problems(roster) == []
    assert roster["as_of"] == subnational.LEGAL_SUBNATIONAL_AS_OF


def test_indias_withdrawn_codes_are_kept_as_former_codes():
    india = next(f for f in _roster()["families"] if f["id"] == "in-states")
    former = {old: m["code"] for m in india["members"] for old in m.get("former_codes") or []}
    assert former == {"IN-CT": "IN-CG", "IN-OR": "IN-OD", "IN-TG": "IN-TS", "IN-UT": "IN-UK"}


def test_roster_problems_catch_a_duplicate_a_foreign_code_and_a_verified_candidate():
    roster = copy.deepcopy(_roster())
    roster["families"][0]["members"].append({"code": "US-CA", "name": "dup"})
    roster["families"][1]["members"].append({"code": "AT-9", "name": "foreign"})
    roster["candidates"][0]["status"] = "fetched"
    del roster["candidates"][1]["robots"]
    problems = " | ".join(subnational.roster_problems(roster))
    for needle in ("US-CA is listed twice", "'AT-9' is not an ISO 3166-2 code", "status must be 'lead'", "robots must be recorded"):
        assert needle in problems


def test_no_candidate_is_a_catalogue_row_except_the_host_the_catalogue_already_holds():
    """The file is never read by the catalogue loader, so a candidate is never registered or fetched. The one host both
    name is India Code, which the catalogue already holds as India's national source."""
    cat = law_catalog.load_legal_catalog()
    domains = {s["domain"] for s in cat["sources"]}
    for cand in _roster()["candidates"]:
        assert (cand["domain"] in domains) is bool(cand.get("catalogued_host")), cand["domain"]
        assert cand["robots"]["state"] and cand["licence"] and cand["licence_basis"]
    src = (_ROOT / "src" / "law" / "catalog.py").read_text(encoding="utf-8")
    assert "legal_subnational" not in src


# ---------------------------------------------------------------------------
# The report's section
# ---------------------------------------------------------------------------


def _fam(report: dict, fid: str) -> dict:
    return next(f for f in report["families"] if f["id"] == fid)


def test_on_a_fresh_install_nothing_is_tracked_and_nothing_is_verified():
    report = subnational.subnational_report([], law_catalog.load_legal_catalog(), _roster())
    assert report["state"] == "checked" and report["jurisdictions"] == 130
    assert report["by_state"]["tracked"] == 0
    assert report["by_state"]["verified-not-yet-tracked"] == 0, "only leads name a subdivision today"
    assert _fam(report, "in-states")["states"]["unverified"] == 28  # India Code's State Acts, a lead
    # LexFind is an index, not the cantons' publisher: R1007 keeps it off, so the cantons have no eligible source
    assert _fam(report, "ch-cantons")["states"]["no-eligible-source"] == 26
    us = _fam(report, "us-states")["by_state"]
    assert us["unverified"] == ["US-CA", "US-NY"] and len(us["no-eligible-source"]) == 48
    # the units option (b) does not name are reported, apart, never in the family counts
    assert "IN-DL" in _fam(report, "in-states")["beyond_family"]["no-eligible-source"]
    assert sum(_fam(report, "us-states")["states"].values()) == 50


def test_an_unread_catalogue_looks_nothing_up_and_writes_null_never_zero():
    """Row 272's rule: a state nothing looked up is null. Tracked too: it reads the catalogue's declarations."""
    report = subnational.subnational_report([], None, _roster(), reason="unreadable")
    assert report["state"] == "unchecked" and report["reason"] == "unreadable"
    assert report["by_state"]["unchecked"] == 130
    assert all(report["by_state"][st] is None for st in subnational.STATES)
    india = _fam(report, "in-states")
    assert india["states"]["tracked"] is None and india["by_state"]["unverified"] is None
    assert len(india["by_state"]["unchecked"]) == 28


def test_an_absent_or_broken_roster_ends_the_section_unchecked_with_its_reason(tmp_path):
    out = subnational.subnational_report([], {}, None, roster_error="the subnational roster is malformed (1 problem(s))")
    assert out["state"] == "unchecked" and out["families"] is None and out["jurisdictions"] is None
    broken = tmp_path / "r.yml"
    broken.write_text("schema: nope\nfamilies: []\n", encoding="utf-8")
    with pytest.raises(subnational.SubnationalRosterUnreadable):
        subnational.load_roster(broken)
    assert subnational.load_roster(tmp_path / "absent.yml") is None


def _doc(url: str, *, text: str | None = "held", category: str = "legislation") -> SimpleNamespace:
    return SimpleNamespace(jurisdiction="in", url=url, baseline_text=text, category=category)


def test_verified_needs_a_verified_catalogue_source_and_tracked_needs_held_text():
    cat = law_catalog.load_legal_catalog(_CATALOGUE, _FIX / "absent.yml")
    docs = [
        _doc("https://statutes.zzz.test/ka/2020/5"),
        _doc("https://statutes.zzz.test/tg/2020/5", text=None),  # nothing of it is held: states nothing (row 814)
        _doc("https://statutes.zzz.test/rel/1"),
    ]
    report = subnational.subnational_report(docs, cat, _roster())
    india = _fam(report, "in-states")["by_state"]
    assert india["tracked"] == ["IN-KA"]
    assert "IN-TS" not in india["tracked"]
    assert report["tracked_subdivisions_not_listed"] == ["r9999001"]
    # the synthetic cantonal source says [all] but nobody verified it: every canton is unverified, none verified
    ch = _fam(report, "ch-cantons")["states"]
    assert ch["unverified"] == 26 and ch["verified-not-yet-tracked"] == 0
    # a verification recorded on the cantonal source reaches only the cantons it NAMES; "[all]" stays unverified
    for s in cat["sources"]:
        if s["domain"] == "cantons.zzz.test":
            s["verification"] = {"status": "fetched"}
            s["subdivisions"] = ["all", "CH-ZH"]
    ch = _fam(subnational.subnational_report(docs, cat, _roster()), "ch-cantons")["by_state"]
    assert ch["verified-not-yet-tracked"] == ["CH-ZH"] and len(ch["unverified"]) == 25


def test_a_national_verification_never_reaches_every_state_through_all():
    """[all] on a source verified as a NATIONAL portal would mark 28 states verified with no state section read."""
    cat = {"sources": [{"domain": "x.zzz.test", "country": "in", "source_type": "legal", "subdivisions": ["all", "IN-KA"],
                        "verification": {"status": "fetched"}}], "documents": []}
    india = _fam(subnational.subnational_report([], cat, _roster()), "in-states")["by_state"]
    assert india["verified-not-yet-tracked"] == ["IN-KA"]
    assert len(india["unverified"]) == 27


def test_a_candidate_serving_a_typo_or_a_foreign_code_is_a_roster_problem():
    roster = copy.deepcopy(_roster())
    roster["candidates"][2]["serves"] = ["US-CAL", "DE-BY"]
    problems = subnational.roster_problems(roster)
    assert any("'US-CAL'" in p for p in problems) and any("'DE-BY'" in p for p in problems)


def test_one_law_declared_with_and_without_a_subdivision_is_named_not_split():
    from src.law.declared import consistency_problems

    rows = [
        {"jurisdiction": "de", "url": "https://x.zzz.test/de", "identity": {"scheme": "act-number", "value": "2020/5"},
         "subdivision": "DE-BY"},
        {"jurisdiction": "de", "url": "https://x.zzz.test/en", "identity": {"scheme": "act-number", "value": "2020/5"}},
    ]
    assert any("different subdivisions" in p for p in consistency_problems(rows))


def test_a_value_spelled_like_the_fold_is_refused_and_a_misfiled_row_shows_no_subdivision():
    for folded in ("us-ca/2020/5", "R123/2020", "r123/2020"):
        with pytest.raises(LawModelError, match="starts with a subdivision key"):
            document_identity_for("act-number", jurisdiction_alpha3="USA", value=folded)
    with pytest.raises(LawModelError):
        document_identity_for("act-number", jurisdiction_alpha3="USA", value="5", subdivision="foo")
    # a row the model could not have written (as a crafted backup could carry): another country's code under DEU
    forged = SimpleNamespace(jurisdiction_level="subnational", jurisdiction_alpha3="DEU", document_identity="us-ca/x")
    assert subdivision_of(forged) is None
    eli = SimpleNamespace(jurisdiction_level="subnational", jurisdiction_alpha3="DEU", document_identity="eli/bund/x")
    assert subdivision_of(eli) is None


def test_the_backup_merge_inserts_a_subnational_identity_only_in_the_folded_shape():
    src = (_ROOT / "src" / "backup" / "lane_merge.py").read_text(encoding="utf-8")
    assert "((i.jurisdiction_level = 'subnational') = ({_LAW_FOLD_SHAPE}))" in src


def test_a_subnational_identity_is_not_reminted_unfolded(lane):
    from src.law.model import register_document, remint_identity

    with store.lane_session("law") as ls:
        ident = ensure_identity(ls, scheme="local", jurisdiction_alpha3="IND", value="u", doc_type=None,
                                jurisdiction_level="subnational", subdivision="IN-KA")
        meta = register_document(ls, lane_key="k1", identity=ident, language="en", translation_kind="unrecorded")
        with pytest.raises(LawModelError, match="re-filed from its declaration"):
            remint_identity(ls, meta, scheme="act-number", jurisdiction_alpha3="IND", value="2020/5")


def test_a_withdrawn_code_is_refused_with_the_current_one_named():
    """India's four 2023 changes: a row declaring IN-TG would key Telangana's act apart from the same act declared IN-TS."""
    problems = declaration_problems({"jurisdiction": "in", "url": "https://x.zzz.test/1", "subdivision": "IN-TG"})
    assert problems == ["subdivision IN-TG is a withdrawn ISO 3166-2 code; declare IN-TS"]
    # and a catalogue source's list or a candidate that still names one is placed on the current code, never dropped
    roster = _roster()
    index, former = subnational._code_index(roster)
    assert subnational._named(["IN-OR"], "in-states", roster, index, former) == {"IN-OD"}


def test_the_report_carries_the_section_beside_the_world_block():
    src = (_ROOT / "src" / "law" / "coverage.py").read_text(encoding="utf-8")
    assert '"subnational": _subnational(' in src


# ---------------------------------------------------------------------------
# End to end on the synthetic catalogue: register -> track -> law.db -> reader -> report
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, body: bytes) -> None:
        self.raw_content = body
        self.content = body.decode("utf-8")
        self.content_type = "text/html; charset=utf-8"


class _Fetcher:
    def fetch(self, url, **_kw):
        return _Result((_FIX / _URLS[url]).read_bytes())


@pytest.fixture
def corpus(tmp_path):
    engine = app_sqlite_engine(tmp_path / "corpus.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    engine.dispose()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    store.dispose_all()
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    try:
        store.create_lane("law")
        yield tmp_path
    finally:
        store.dispose_all()


@pytest.fixture
def synthetic_catalogue(tmp_path, monkeypatch):
    monkeypatch.setattr(law_catalog, "LEGAL_CATALOG_PATH", _CATALOGUE)
    monkeypatch.setattr(law_catalog, "GENERATED_CATALOG_PATH", tmp_path / "no-generated-file.yml")
    return _CATALOGUE


def _register_and_track(corpus) -> dict[str, int]:
    fetcher = _Fetcher()
    ids = {}
    with corpus() as session:
        law_catalog.register_documents(session, _CATALOGUE, _FIX / "absent.yml")
        for url in _URLS:
            doc = session.query(LawDocument).filter_by(url=url).one()
            track_document(session, fetcher, doc)
            ids[url] = doc.id
    return ids


def test_one_state_act_end_to_end_is_subnational_with_its_licence_and_two_states_never_merge(corpus, lane, synthetic_catalogue):
    ids = _register_and_track(corpus)
    with store.lane_session("law") as ls:
        rows = {i.document_identity: i for i in ls.query(LawIdentity).all()}
        # Three different laws numbered 2020/5: Karnataka's, Telangana's and the Union's own, which stays national and
        # byte-identical to before R1000.
        assert {"in-ka/2020/5", "in-ts/2020/5", "2020/5"} <= set(rows)
        assert rows["in-ka/2020/5"].jurisdiction_level == "subnational"
        assert rows["in-ka/2020/5"].jurisdiction_alpha3 == "IND"
        assert rows["2020/5"].jurisdiction_level == "national"
        rel = [i for k, i in rows.items() if k.startswith("r9999001/")]
        assert len(rel) == 1 and subdivision_of(rel[0]).is_fallback
        meta = ls.query(LawDocumentMeta).filter_by(identity_id=rows["in-ka/2020/5"].id).one()
        assert meta.licence_id == "cc0-1.0"  # the licence line comes from the serving source

    from src.api.law import view_law_document

    with corpus() as session:
        page = view_law_document(ids["https://statutes.zzz.test/ka/2020/5"], version=None, db=session).body.decode()
        assert re.search(r"<span>Subdivision</span><b><code>IN-KA</code> · <span>IND</span></b>", page)
        assert "CC0 1.0" in page
        page = view_law_document(ids["https://statutes.zzz.test/rel/1"], version=None, db=session).body.decode()
        assert "no ISO 3166-2 code in OpenStreetMap" in page and "r9999001" in page
        page = view_law_document(ids["https://statutes.zzz.test/union/2020/5"], version=None, db=session).body.decode()
        assert "<span>Subdivision</span>" not in page

        docs = session.query(LawDocument).all()
        report = subnational.subnational_report(docs, law_catalog.load_legal_catalog(), _roster())
        assert _fam(report, "in-states")["by_state"]["tracked"] == ["IN-KA", "IN-TS"]


def test_the_synthetic_catalogue_names_no_real_host():
    data = yaml.safe_load(_CATALOGUE.read_text(encoding="utf-8"))
    for row in [*data["sources"], *data["documents"]]:
        host = row.get("domain") or re.sub(r"^https://([^/]+)/.*$", r"\1", row["url"])
        assert host.endswith(".zzz.test"), host


# ---------------------------------------------------------------------------
# S3: the unreached list in the gate's section 3, and the read-back
# ---------------------------------------------------------------------------


def test_the_gate_lists_every_unreached_jurisdiction_exactly_as_the_report_states_it():
    """The list is generated from the report on a fresh install with the shipped catalogue, so the gate and the report
    cannot disagree: regenerate with ``python -c`` per the gate's note if the roster or the catalogue moves."""
    report = subnational.subnational_report([], law_catalog.load_legal_catalog(), _roster())
    table = subnational.unreached_markdown(report)
    gate = _GATE.read_text(encoding="utf-8")
    assert table in gate, "the 0.7 gate's section 3 subnational list is stale; regenerate it from unreached_markdown()"
    codes = set(re.findall(r"\b[A-Z]{2}-[A-Z0-9]{1,3}\b", table))
    assert len(codes) == 130 + 18  # every member and every unit beyond a family: nothing is tracked on a fresh install


def test_the_readback_prints_the_subnational_section(tmp_path):
    report = subnational.subnational_report([], law_catalog.load_legal_catalog(), _roster())
    spec = importlib.util.spec_from_file_location("law_coverage_readback", _ROOT / "scripts" / "law_coverage_readback.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    lines = mod.subnational_lines(report)
    assert lines[0].startswith("subnational (R1000): 130 jurisdictions in 5 families")
    assert any("CHE, 26 members" in line for line in lines)
    assert mod.subnational_lines(None)[0].startswith("subnational: absent")


def test_the_vetting_board_is_regenerated():
    # bytes, not text: the script writes UTF-8 whatever the console's code page (it failed on Windows' cp1252)
    out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "law_vetting_board.py")], capture_output=True,
                         check=True, cwd=_ROOT)
    assert out.stdout == (_ROOT / "docs" / "product" / "LAW_VETTING_BOARD.md").read_bytes()


# ---------------------------------------------------------------------------
# R1007: a source with no explicit licence enters only as the official publisher, with a cited basis, enacted text only
# ---------------------------------------------------------------------------


def _cand(**over) -> dict:
    base = {
        "domain": "statutes.zzz.test", "family": "in-states", "serves": ["IN-KA"], "status": "lead",
        "robots": {"state": "not-read", "note": "fixture"}, "terms": {"automated": "not-read"},
        "licence": "unknown", "licence_basis": "fixture",
        "publisher": {"official": "yes", "note": "fixture"},
        "copyright_basis": {"kind": "reproduction-permitted", "citation": "fixture Act s. 1"},
        "enacted_text_only": True,
    }
    base.update(over)
    return base


def _roster_with(cand: dict) -> dict:
    data = dict(yaml.safe_load(subnational.SUBNATIONAL_PATH.read_text(encoding="utf-8")))
    data["candidates"] = [cand]
    return data


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"publisher": {"official": True}}, "publisher.official"),  # an unquoted YAML yes is a bool, never a state
        ({"copyright_basis": {"kind": "outside-copyright"}}, "needs its citation"),
        ({"copyright_basis": {"kind": "public-domain-ish", "citation": "x"}}, "copyright_basis.kind"),
        ({"enacted_text_only": "yes"}, "enacted_text_only must be true or false"),
        ({"terms": {"automated": "ok"}}, "terms.automated"),
        ({"terms": None}, "terms.automated"),
        # each of R1007's four conditions, failed, keeps the source off the catalogue
        ({"publisher": {"official": "no"}}, "status must be 'off-catalogue'"),
        ({"robots": {"state": "disallowed", "note": "x"}}, "status must be 'off-catalogue'"),
        ({"terms": {"automated": "forbidden"}}, "status must be 'off-catalogue'"),
        ({"copyright_basis": {"kind": "doubtful"}}, "status must be 'off-catalogue'"),
        ({"enacted_text_only": False}, "status must be 'off-catalogue'"),
        ({"status": "off-catalogue", "off_catalogue_reason": "x"}, "needs a failed R1007 condition"),
        ({"status": "off-catalogue", "publisher": {"official": "no"}}, "needs off_catalogue_reason"),
        ({"status": "verified"}, "status must be 'lead' or 'off-catalogue'"),
    ],
)
def test_r1007_refuses_a_candidate_that_does_not_record_its_four_conditions(over, needle):
    problems = subnational.roster_problems(_roster_with(_cand(**over)))
    assert any(needle in p for p in problems), problems


def test_r1007_a_clean_candidate_and_a_clean_off_catalogue_one_pass():
    assert subnational.roster_problems(_roster_with(_cand())) == []
    off = _cand(status="off-catalogue", publisher={"official": "no"}, off_catalogue_reason="an index, not the publisher")
    assert subnational.roster_problems(_roster_with(off)) == []
    # terms that forbid bulk retrieval win over a sound basis (R1007)
    barred = _cand(status="off-catalogue", terms={"automated": "forbidden"}, off_catalogue_reason="terms forbid it")
    assert subnational.roster_problems(_roster_with(barred)) == []


def test_r1007_an_off_catalogue_candidate_leaves_its_regions_without_an_eligible_source():
    off = _cand(status="off-catalogue", publisher={"official": "no"}, off_catalogue_reason="an index, not the publisher")
    report = subnational.subnational_report([], {"sources": []}, _roster_with(off))
    ind = next(f for f in report["families"] if f["id"] == "in-states")
    assert "IN-KA" in ind["by_state"]["no-eligible-source"]
    assert "IN-KA" not in ind["by_state"]["unverified"]
    assert "an index, not the publisher" in subnational.unreached_markdown(report)


def test_r1007_the_board_labels_the_basis_as_an_ai_reading():
    board = Path(__file__).resolve().parents[1].joinpath("docs/product/LAW_VETTING_BOARD.md").read_text(encoding="utf-8")
    assert "Basis (AI reading, not legal advice)" in board
    assert "off-catalogue" in board  # lexfind.ch: an index, not the cantons' publisher
