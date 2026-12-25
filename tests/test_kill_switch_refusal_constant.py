"""The kill switch's refusal sentence is defined ONCE and the reader is built from it (ruling R317).

The sentence was a string literal at five raise sites in ``src/ingest/__init__.py`` and one in ``src/safety/fetcher.py``, with the reader
(``fetch_verdict._OFFLINE_RE``) and the law tracker each holding their own copy of its opening words. A rewording at one writer would have
left the readers matching a sentence nobody raises any more, and the failure would have been silent: a refusal read as the HOST's failure
(R293, R297, R298 are all that one mistake). Now ``KILL_SWITCH_REFUSAL`` is the sentence, ``KILL_SWITCH_REFUSAL_HEAD`` its opening words, every
writer says the constant, and the reader's first alternative is built from the head.

A subclass of ``FetchFailed`` was considered and refused: most callers classify STORED strings (verdict JSON, queue state, diagnostics) and the
wrapped shapes carry the sentence inside another exception's text, so the text match has to stay; this only stops the copies from drifting.

The same defect in a second place (ruling R328): nineteen routes and loaders that refuse UP FRONT, before any request is built, each spelled
``network refused: airplane mode is engaged`` as a literal of their own, and the one reader of the text in ``src/``
(``_wikidataRefusedByAirplaneMode`` in ``src/static/app-insights.js``, its branch for a message with no HTTP status) kept a copy that nothing tied
to them. ``NETWORK_REFUSED`` is that sentence, defined beside the fetcher's, and the second half of this file pins it the way the first half pins
the fetcher's: no other file spells it, every use is the constant imported from its definition (through whatever alias), the count of uses is a
number that names what it protects, and the shipped JS reader is driven with the constant (``test_wikidata_refusal_toast.py``).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from src.ingest import (
    EthicalFetcher,
    FetchFailed,
    activate_kill_switch,
    clear_kill_switch,
    fetch_verdict,
    kill_switch_active,
)
from src.ingest.fetch_verdict import (
    KILL_SWITCH_REFUSAL,
    KILL_SWITCH_REFUSAL_HEAD,
    NETWORK_REFUSED,
    classify_fetch_failure,
    is_kill_switch_refusal,
)
from tests._app_engine import app_sqlite_engine

_SRC = Path(__file__).resolve().parent.parent / "src"
_TAIL = "collection stopped by operator"
_HEAD_WORDS = "kill switch is active"
_DEFINITION = "src/ingest/fetch_verdict.py"
# The only other files under ``src/`` that spell the opening words, each with its OWN sentence (not the fetcher's refusal), and why. A file added
# here is a conscious decision that it is not a second copy of the reader's pattern (``src/law/track.py`` was one, and now says the constant).
_OWN_SENTENCES = {
    "src/wiki/ores.py": "the ORES scorer's note: 'the network kill switch is active (airplane mode)'",
    "src/wiki/stream.py": "the dump stream's stop: 'network kill switch is active (airplane mode) -- {doing} was refused'",
}
# A Stop through an HTTP proxy, as OSM measured it (R320): the request error is wrapped. Since R620 the reader has an alternative for this
# shape, spelled from its first word (tests/test_refusal_r620.py takes it from the real guard through a loopback proxy).
_PROXY_SHAPED_STOP = (
    "request error for https://h.test/a: ('Connection aborted.', AirplaneModeError(\"airplane mode is engaged: refusing a network "
    "connection to 'h.test'. No packet leaves the machine while offline\"))"
)

# What the pattern said BEFORE the head became a constant, copied here so the change is proved to be a pure refactor of the reader. Its
# second alternative has since been narrowed on purpose (OPEN_QUEUE 2026-11-08 item 42: a host's status line could carry the guard's words
# after its ``.*``): the corpus below holds the real urllib3 shape, which both accept, and the host-written shapes on which they differ are
# pinned in tests/test_refusal_wrapped_shape.py. R620 added one shape it never read (the Stop through a loopback HTTP proxy) and dropped the
# inert ``re.DOTALL``: the proxy shape is the one deliberate difference below, and the flags are pinned to their new value.
_OLD_OFFLINE_RE = re.compile(
    r"^\s*(?:[\w.]+:\s*)?(?:network kill switch is active|airplane mode is engaged: refusing a network connection)\b"
    r"|^\s*request error for \S+: .*Failed to establish a new connection: airplane mode is engaged: refusing a network connection"
    r"|^\s*cannot resolve host (?:'[^'\s\\]*'|\"[^\"\s\\]*\"): airplane mode is engaged: refusing a network connection",
    re.IGNORECASE | re.DOTALL,
)


@pytest.fixture(autouse=True)
def _switch_clear():
    was = kill_switch_active()
    clear_kill_switch()
    yield
    (activate_kill_switch if was else clear_kill_switch)()


def _folded(node: ast.AST) -> str | None:
    """The text a string EXPRESSION builds when every piece of it is a constant: a literal, ``"a" + "b"``, an f-string (each placeholder is a
    NUL, which no sentence contains, so a sentence cut by a placeholder is not one). ``None`` for anything that needs a value to be known."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded(node.left), _folded(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        return "".join("\x00" if isinstance(v, ast.FormattedValue) else (_folded(v) or "") for v in node.values)
    return None


def _string_constants(path: Path):
    """Every string (and bytes) constant in the code of ``path``, lower-cased, docstrings left out: a docstring quotes the sentence, it does not
    raise it, and a lesson or a comment that quotes it must not fail the scan. A sentence assembled from constant pieces (``+`` on strings, the
    pieces of an f-string) is read as the text it builds. What it does NOT see, stated so nobody assumes it does: a sentence assembled from a VALUE
    (a variable, ``.join``, ``.format``) or by ``%``, ``+=`` or ``b"..." + b"..."``, which a reader of the diff has to catch."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in docstrings:
            if isinstance(node.value, bytes):
                yield node.value.decode("utf-8", errors="replace").lower()
            elif isinstance(node.value, str):
                yield node.value.lower()
        elif isinstance(node, (ast.BinOp, ast.JoinedStr)):
            folded = _folded(node)
            if folded is not None:
                yield folded.lower()


def test_the_constants_say_what_the_sentence_always_said():
    assert KILL_SWITCH_REFUSAL == "network kill switch is active -- collection stopped by operator"
    assert KILL_SWITCH_REFUSAL.startswith(KILL_SWITCH_REFUSAL_HEAD) and KILL_SWITCH_REFUSAL_HEAD == "network kill switch is active"
    assert is_kill_switch_refusal(KILL_SWITCH_REFUSAL) and classify_fetch_failure(KILL_SWITCH_REFUSAL) == "offline"


def _squashed(text: str) -> str:
    """``text`` without any whitespace: the JS reader matches ``network refused:\\s*airplane``, so a copy with a space dropped at a line wrap, or doubled,
    is still a copy of the sentence for the one reader that matters."""
    return "".join(text.split())


def _holders(needle: str, root: Path = _SRC, squash: bool = False) -> list[str]:
    needle = _squashed(needle) if squash else needle
    return sorted(
        str(path.relative_to(root.parent)).replace("\\", "/")
        for path in root.rglob("*.py")
        if any(needle in (_squashed(value) if squash else value) for value in _string_constants(path))
    )


def _non_python_holders(needle: str, root: Path = _SRC, squash: bool = False) -> list[str]:
    """A JS, HTML, JSON or YAML file under ``root`` that holds ``needle`` (case-folded) anywhere in its text, docstring-free rule not applying:
    those files have no docstrings to exempt."""
    needle = _squashed(needle) if squash else needle
    out = []
    for path in root.rglob("*"):
        if path.suffix in {".js", ".html", ".json", ".yml", ".yaml"}:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            if needle in (_squashed(text) if squash else text):
                out.append(str(path.relative_to(root.parent)).replace("\\", "/"))
    return sorted(out)


def test_no_other_file_under_src_spells_the_sentence_out():
    """A literal copy of the sentence is where the drift would start. The scan reads code, case-folded, bytes included, so a docstring or a
    comment that quotes the sentence does not fail it and a capitalised or bytes copy does not slip past it."""
    assert _holders(_TAIL) == [_DEFINITION], "the refusal sentence is spelled out outside its definition"
    elsewhere = _non_python_holders(_TAIL)  # a JS, HTML, JSON or YAML file under src/ is not a Python module, but it could carry the sentence as well
    assert elsewhere == [], f"the refusal sentence is spelled out in a non-Python file: {elsewhere}"


def test_no_other_file_under_src_holds_the_opening_words_as_a_pattern_of_its_own():
    """The shape ``src/law/track.py`` had: a second module keeps the HEAD of the sentence to recognise it, and a rewording at the definition
    leaves that copy matching a sentence nobody raises. EVERY file under ``src/`` is scanned, not a list of the ones known today; the files
    that hold the words for a sentence of their own are named above, each with its reason."""
    assert _holders(_HEAD_WORDS) == sorted([_DEFINITION, *_OWN_SENTENCES]), (
        "a file under src/ spells the refusal's opening words; say KILL_SWITCH_REFUSAL / KILL_SWITCH_REFUSAL_HEAD instead, or, if it is a "
        "sentence of its own, add it to _OWN_SENTENCES with the reason"
    )


def test_every_raise_site_raises_the_constant_and_the_reader_reads_it():
    """Each writer is DRIVEN with the switch engaged (the sites are not the same code path), not matched by name."""
    from src.safety.fetcher import GuardedSession, NetworkBlocked

    f = EthicalFetcher(min_interval_s=0, retry_backoff_s=0)
    activate_kill_switch()
    raised: dict[str, BaseException] = {}
    for label, call, kind in (
        ("fetch", lambda: f.fetch("https://h.test/a"), FetchFailed),
        ("declared_sitemaps", lambda: f.declared_sitemaps("https://h.test/a"), FetchFailed),
        ("_guard_target", lambda: f._guard_target("h.test"), FetchFailed),
        ("_guarded_redirect_get", lambda: f._guarded_redirect_get("https://h.test/robots.txt"), FetchFailed),
        ("GuardedSession.request", lambda: GuardedSession().get("https://h.test/a"), NetworkBlocked),
    ):
        with pytest.raises(kind) as caught:
            call()
        raised[label] = caught.value
    for label, exc in raised.items():
        assert str(exc) == KILL_SWITCH_REFUSAL, label
        assert is_kill_switch_refusal(str(exc)) and classify_fetch_failure(str(exc)) == "offline", label


def test_the_robots_read_site_raises_the_constant_when_the_switch_cuts_the_read(tmp_path):
    """The fifth FetchFailed site (R297), reached only when the switch is set after the earlier checks passed."""
    from urllib.parse import urlparse

    import requests

    f = EthicalFetcher(min_interval_s=0, retry_backoff_s=0, robots_cache_path=tmp_path / "robots.json")
    f._guard_target = lambda host: None  # type: ignore[method-assign]

    def cut_off(url, **_kw):
        activate_kill_switch()
        raise requests.ConnectionError("cut")

    f._guarded_redirect_get = cut_off  # type: ignore[method-assign]
    with pytest.raises(FetchFailed) as caught:
        f._get_robots("https://h.test", urlparse("https://h.test/a"))
    assert str(caught.value) == KILL_SWITCH_REFUSAL


def test_the_reader_is_built_from_the_head_and_accepts_exactly_what_it_accepted():
    assert re.escape(KILL_SWITCH_REFUSAL_HEAD) in fetch_verdict._OFFLINE_RE.pattern
    corpus = [
        KILL_SWITCH_REFUSAL,
        "FetchFailed: " + KILL_SWITCH_REFUSAL,
        "  " + KILL_SWITCH_REFUSAL,
        "NETWORK KILL SWITCH IS ACTIVE -- collection stopped",
        "network kill switch is active",
        "network kill switch is active (airplane mode) -- a download was refused",
        "network kill switch is actively refusing",
        "the network kill switch is active",
        "xnetwork kill switch is active",
        "HTTP 503 for https://h.test/a (server said: " + KILL_SWITCH_REFUSAL + ")",
        "redirect to unsupported URL: 'ftp://h.test/" + KILL_SWITCH_REFUSAL + "'",
        "airplane mode is engaged: refusing a network connection to 'h.test'. No packet leaves the machine while offline",
        "request error for https://h.test/a: HTTPSConnectionPool(host='h.test', port=443): Max retries exceeded with url: /a "
        "(Caused by NewConnectionError(\"HTTPSConnection(host='h.test', port=443): Failed to establish a new connection: "
        "airplane mode is engaged: refusing a network connection to 'h.test'\"))",
        "cannot resolve host 'h.test': airplane mode is engaged: refusing a network connection to 'h.test'",
        "cannot resolve host 'a b': airplane mode is engaged: refusing a network connection to 'a b'",
        "cannot resolve host 'h.test': [Errno -2] Name or service not known",
        "HTTPSConnectionPool(host='a.example', port=443): Max retries exceeded with url: /robots.txt (Caused by NewConnectionError(...))",
        "",
        "the kill switch of the CDN fired",
    ]
    assert len(corpus) == 19
    for text in corpus:
        assert bool(fetch_verdict._OFFLINE_RE.match(text)) == bool(_OLD_OFFLINE_RE.match(text)), text
    # the one deliberate difference (R620): the Stop through a loopback HTTP proxy, which the old pattern did not read
    assert fetch_verdict._OFFLINE_RE.match(_PROXY_SHAPED_STOP) and not _OLD_OFFLINE_RE.match(_PROXY_SHAPED_STOP)
    # the flags: re.DOTALL dropped by R620 (no "." in the pattern stood outside a class or an escape, so it changed nothing)
    assert _OLD_OFFLINE_RE.flags == re.compile("", re.IGNORECASE | re.DOTALL).flags
    assert fetch_verdict._OFFLINE_RE.flags == re.compile("", re.IGNORECASE).flags


def test_a_stop_through_an_http_proxy_is_read_by_its_whole_construction_not_by_a_widening():
    """R320 read a Stop through an HTTP proxy as a requests error wrapping the guard's sentence, which the start anchor (R298) refused, and the
    callers that can meet it read ``kill_switch_active()`` after each check (they still do). R620 reads it by urllib3's whole construction
    from the first word, the way R616 reads the pool sentence: no gap a host could write into, so it is not the widening R320 refused. The
    first alternative, built from the constant, still does not read it (it is not our sentence at the START)."""
    assert is_kill_switch_refusal(_PROXY_SHAPED_STOP)
    assert classify_fetch_failure(_PROXY_SHAPED_STOP) == "offline"
    first = re.compile(fetch_verdict._OFFLINE_RE.pattern.split("|^", 1)[0], fetch_verdict._OFFLINE_RE.flags)
    assert not first.match(_PROXY_SHAPED_STOP)



def test_the_law_tracker_reads_the_head_and_not_the_wider_predicate():
    """``track_document`` tests ``startswith(KILL_SWITCH_REFUSAL_HEAD)``, which is NARROWER than ``is_kill_switch_refusal`` on purpose (R293, and
    the PR that made the constant says so). The socket guard's sentence as ``requests`` wraps it is a refusal for the predicate, and with the
    switch CLEAR again the tracker must still read it as an ordinary failed request that stamps its back-off: moving the tracker onto the
    predicate is a widening of R293 and a decision of its own, so this pins today's behaviour until someone makes it."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.orm import sessionmaker

    from src.database.models import Base, LawDocument
    from src.law.track import track_document

    wrapped = (
        "request error for https://gazette.test/act1: HTTPSConnectionPool(host='gazette.test', port=443): Max retries exceeded with url: "
        "/act1 (Caused by NewConnectionError(\"HTTPSConnection(host='gazette.test', port=443): Failed to establish a new connection: "
        "airplane mode is engaged: refusing a network connection to 'gazette.test'\"))"
    )
    assert is_kill_switch_refusal(wrapped), "premise: the predicate reads this shape as a refusal"

    class _Raises:
        def __init__(self, exc):
            self.exc = exc

        def fetch(self, url, **_kw):
            raise self.exc

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, future=True)()
    doc = LawDocument(
        jurisdiction="uk", title="Act", url="https://gazette.test/act1", watched=True, last_status="unchanged",
        last_checked_at=datetime.now(UTC) - timedelta(days=3),
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    before = doc.last_checked_at  # read back from the store, the way the tracker sees it

    out = track_document(db, _Raises(FetchFailed(wrapped)), doc)  # the switch is CLEAR here
    db.refresh(doc)
    assert out["status"] == "error" and "offline" not in out
    assert doc.last_checked_at > before, "a failed request made by the tracker keeps its stamp"

    # control: the fetcher's own sentence IS the refusal that made no request, and restores the stamp
    doc.last_checked_at = before
    db.commit()
    out = track_document(db, _Raises(FetchFailed(KILL_SWITCH_REFUSAL)), doc)
    db.refresh(doc)
    assert out["offline"] is True and doc.last_checked_at == before


# --- THE PRE-CHECK SENTENCE (R328) ---------------------------------------------------------------------------------------------------------
# What the count below protects: the routes and loaders that refuse UP FRONT (``if kill_switch_active(): raise ...``) and say ``NETWORK_REFUSED``,
# measured on 2026-10-27 at 854610514 (main) and at 1fd3040f8 (the same sites, one more commit): eight HTTP 409 details (governments,
# source_management x2, entities, insights, discovery x2, ingestion; nine with ipcc), four statistics fetchers (seven from 2026-11-07: fetch_gistemp, fetch_usgs_quakes, fetch_owid_dataset; eight with fetch_ghcnd_station, nine with fetch_nsidc, ten with fetch_oni), three catalogue loaders, two entity loaders, the
# ring loader, the mailbox import and the IPCC SPM loader (ingest/ipcc_spm.py): 9 + 10 + 3 + 2 + 1 + 1 + 1 = 27, recounted 2026-11-09; 28 with the climate fetch endpoint (api/climate.py, 2026-11-13, R661); 29 with the place anomaly endpoint (api/weather.py, R675); 30 with the weather context endpoint (api/weather.py, R683); 31 with
# the stats bounded read's between-chunk check (stats/fetch.py _bounded_get, review row 19: Stop ends a download under way); 35 with the medical
# fetch (R750: medical/fetch.py's run_fetch and _get pre-checks and its mid-run airplane-mode reason, and api/medical.py's 409). A thirty-sixth site that says the constant is a conscious change of this number, which is the point of pinning
# it; a site that goes back to a literal fails the scan above it.
# 36 with the climate failure token (row 265: src/stats/climate.py failure_reason reads it to name the stats fetchers' own refusal as the kill switch, #14e).
# 40 with the Crossref retraction check (row 1002, R1004: medical/crossref.py's run_check and _ask pre-checks and its mid-run airplane-mode
# reason, and api/medical.py's 409 for POST /api/medical/crossref).
# 44 with the UCDP conflict fetch (row 1149: conflict/fetch.py's two download pre-checks and its failure token, and api/conflict.py's 409
# for POST /api/conflict/fetch).
# 45 with the IPCC report whose reader airplane mode ended (row 1337: ingest/ipcc_spm.py names the switch, never a broken document).
# 46 with the reading of a publisher's list of laws (row 1367: api/law_collections.py's 409 for POST /api/law/collections/{key}/list).
_PRE_CHECK_SITES = 46
_CONSTANT = "NETWORK_REFUSED"
_DEFINING_MODULE = "src.ingest.fetch_verdict"


def _constant_uses(path: Path) -> tuple[int, set[str], list[str]]:
    """How many times ``path`` READS the constant, by whatever name it bound it to, where it imported it from, and which names it rebinds.

    Aliases are followed in the three ways code can bring the constant in: ``from src.ingest.fetch_verdict import NETWORK_REFUSED [as X]`` (the
    name is X), ``from src.ingest import fetch_verdict [as M]`` and ``import src.ingest.fetch_verdict [as M]`` (the read is ``M.NETWORK_REFUSED``,
    or the whole dotted path when there is no alias). A relative import of the name is returned as its dots and so fails the source check even
    inside ``src/ingest/``: the nineteen sites import it by its absolute name, and a relative spelling is a choice to make on purpose. The count
    is of READS BY NAME; it does not drive the sites (the fetcher's half of this file does), so a dead read beside a raise of other text still
    counts, which the literal scan and the byte-for-byte comparison in the lesson cover."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    modules: set[str] = set()
    sources: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == _CONSTANT:
                    names.add(alias.asname or alias.name)
                    sources.add(source)
                elif f"{source}.{alias.name}" == _DEFINING_MODULE:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _DEFINING_MODULE:
                    modules.add(alias.asname or alias.name)
    uses = 0
    rebound: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in names:
            if isinstance(node.ctx, ast.Load):
                uses += 1
            else:
                rebound.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr == _CONSTANT and ast.unparse(node.value) in modules:
            uses += 1
    return uses, sources, rebound


def test_the_constant_is_the_sentence_the_nineteen_sites_said_and_the_verdict_reader_leaves_it_alone():
    assert NETWORK_REFUSED == "network refused: airplane mode is engaged"
    # Not the fetcher's sentence and not read by its reader: a route that refuses before it builds a request is not a failed fetch, and the
    # verdict reader keeps bucketing it as "other" exactly as it did when the sentence was nineteen literals.
    assert not is_kill_switch_refusal(NETWORK_REFUSED) and classify_fetch_failure(NETWORK_REFUSED) == "other"
    assert not NETWORK_REFUSED.startswith(KILL_SWITCH_REFUSAL_HEAD)


def test_no_file_under_src_spells_the_pre_check_sentence_but_its_definition():
    """Read as code, case-folded, bytes and ``"a" + "b"`` and f-string pieces included, and with every run of whitespace squeezed out on both
    sides (the JS reader matches ``network refused:\\s*airplane``, so a space lost at a line wrap is the same copy). NO exclusion list: the
    sentence has no second home, and a longer sentence a writer builds on it (``f"{NETWORK_REFUSED}, so Wikidata labels ..."``) does not contain
    it as a literal."""
    needle = NETWORK_REFUSED.lower()
    assert _holders(needle, squash=True) == [_DEFINITION], "the pre-check sentence is spelled out outside its definition; say NETWORK_REFUSED"
    elsewhere = _non_python_holders(needle, squash=True)
    assert elsewhere == [], f"the pre-check sentence is spelled out in a non-Python file: {elsewhere}"


def test_every_pre_check_site_says_the_constant_and_imports_it_from_its_definition():
    total = 0
    for path in sorted(_SRC.rglob("*.py")):
        uses, sources, rebound = _constant_uses(path)
        rel = str(path.relative_to(_SRC.parent)).replace("\\", "/")
        assert sources <= {_DEFINING_MODULE}, f"{rel} imports {_CONSTANT} from {sources}; the one definition is {_DEFINING_MODULE}"
        assert not rebound, f"{rel} rebinds {rebound}"
        total += uses
    assert total == _PRE_CHECK_SITES, f"{total} reads of {_CONSTANT} under src/, not the {_PRE_CHECK_SITES} pre-check sites this pins"


def _unparsed(node: ast.AST) -> str:
    return ast.unparse(ast.fix_missing_locations(node)) + "\n"


def test_the_pre_check_detectors_detect(tmp_path):
    """The empty-X trap: a scan that finds nothing also finds no stray copy. Each way a copy can come back is PLANTED in a scratch tree.

    The plants are written by ``ast.unparse`` from pieces of the constant itself, split at a position (never at a separator) and quoted by ``repr``,
    so ANY reader-compatible rewording of the constant (no colon, a non-ASCII dash, a quote or a brace in it) changes the plants and does not break
    this test: a test that fails for a second reason hides the first."""
    root = tmp_path / "src"
    root.mkdir()
    k = len(NETWORK_REFUSED) // 2
    first, second = NETWORK_REFUSED[:k], NETWORK_REFUSED[k:]
    constant = ast.Constant
    placeholder = ast.FormattedValue(value=ast.Name(id="x", ctx=ast.Load()), conversion=-1)
    stmt = lambda value: _unparsed(ast.Assign(targets=[ast.Name(id="MSG", ctx=ast.Store())], value=value, lineno=1))  # noqa: E731
    planted = {
        "literal.py": stmt(constant(NETWORK_REFUSED[:1].upper() + NETWORK_REFUSED[1:])),  # case-folded by the scan
        "bytes_copy.py": stmt(constant(NETWORK_REFUSED.encode("utf-8"))),
        "plus.py": stmt(ast.BinOp(left=constant(first), op=ast.Add(), right=constant(second))),
        "fstring.py": stmt(ast.JoinedStr(values=[constant(NETWORK_REFUSED + ", so "), placeholder, constant(" cannot be read")])),
        "split_by_placeholder.py": stmt(ast.JoinedStr(values=[constant(first), placeholder, constant(second)])),  # a different text: NOT a copy
        "docstring_only.py": _unparsed(ast.Expr(value=constant(NETWORK_REFUSED))),  # quotes it, does not raise it
        "whitespace_dropped.py": stmt(ast.BinOp(left=constant(NETWORK_REFUSED.replace(" ", "", 1)), op=ast.Add(), right=constant(""))),
    }
    for name, body in planted.items():
        (root / name).write_text(body, encoding="utf-8")
    needle = NETWORK_REFUSED.lower()
    assert _holders(needle, root) == ["src/bytes_copy.py", "src/fstring.py", "src/literal.py", "src/plus.py"]
    # with whitespace squeezed out (what the real scan does) the copy that lost a space is caught as well
    assert _holders(needle, root, squash=True) == ["src/bytes_copy.py", "src/fstring.py", "src/literal.py", "src/plus.py", "src/whitespace_dropped.py"]

    # the non-Python half: a copy in a .js, a .json and a .html is found, a .txt (not scanned) and a different text are not
    (root / "reader.js").write_text(f"const m = {NETWORK_REFUSED!r};\n", encoding="utf-8")
    (root / "strings.json").write_text(json.dumps({"k": NETWORK_REFUSED.upper()}, ensure_ascii=False), encoding="utf-8")
    (root / "page.html").write_text(f"<p>{first}   {second}</p>", encoding="utf-8")
    (root / "notes.txt").write_text(NETWORK_REFUSED, encoding="utf-8")
    (root / "other.js").write_text("const m = 'something else entirely';\n", encoding="utf-8")
    assert _non_python_holders(needle, root, squash=True) == ["src/page.html", "src/reader.js", "src/strings.json"]
    assert _non_python_holders(needle, root) == ["src/reader.js", "src/strings.json"]  # the squeezed-out whitespace is what finds page.html

    uses = {
        "plain.py": ("from src.ingest.fetch_verdict import NETWORK_REFUSED\nraise RuntimeError(NETWORK_REFUSED)\n", (1, {_DEFINING_MODULE}, [])),
        "aliased.py": ("from src.ingest.fetch_verdict import NETWORK_REFUSED as REFUSED\nraise RuntimeError(f'{REFUSED}, x')\nREFUSED\n", (2, {_DEFINING_MODULE}, [])),
        "module_alias.py": ("from src.ingest import fetch_verdict as fv\nraise RuntimeError(fv.NETWORK_REFUSED)\n", (1, set(), [])),
        "dotted.py": ("import src.ingest.fetch_verdict\nraise RuntimeError(src.ingest.fetch_verdict.NETWORK_REFUSED)\n", (1, set(), [])),
        "import_as.py": ("import src.ingest.fetch_verdict as fv\nraise RuntimeError(fv.NETWORK_REFUSED)\n", (1, set(), [])),
        "relative.py": ("from .fetch_verdict import NETWORK_REFUSED\nraise RuntimeError(NETWORK_REFUSED)\n", (1, {".fetch_verdict"}, [])),
        "reexport.py": ("from src.ingest import NETWORK_REFUSED\nraise RuntimeError(NETWORK_REFUSED)\n", (1, {"src.ingest"}, [])),
        "rebinds.py": ("from src.ingest.fetch_verdict import NETWORK_REFUSED\nNETWORK_REFUSED = 'x'\n", (0, {_DEFINING_MODULE}, ["NETWORK_REFUSED"])),
        "unrelated.py": ("NETWORK_REFUSED = 'x'\nprint(NETWORK_REFUSED)\n", (0, set(), [])),
    }
    for name, (body, expected) in uses.items():
        (root / name).write_text(body, encoding="utf-8")
        assert _constant_uses(root / name) == expected, name
