"""S1.3 — below the floor, REDUCE *and* DECLINE (2026-09-02 crash analysis, ruling 1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from src.config import machine_floor as MF
from tests.js_source_helper import read_static

# A faked machine size means "a machine of this size", never bounded by the cgroup of the machine running the suite (R302).
pytestmark = pytest.mark.usefixtures("no_cgroup_limit")

_SRC = Path(__file__).resolve().parents[1] / "src"


# --------------------------------------------------------------------------- #
# The verdict.
# --------------------------------------------------------------------------- #
def test_a_small_machine_is_below_the_floor_and_the_reason_carries_the_numbers():
    v = MF.machine_floor(override=False, total_mb=3379.0, available_mb=512.0)
    assert v["below"] is True
    assert v["declines"] is True
    # The three numbers a reader needs: what it has, what is free, what it is judged against.
    assert "3379" in v["reason"]
    assert "512" in v["reason"]
    assert "4096" in v["reason"] or "1024" in v["reason"]


def test_a_machine_below_on_available_alone_is_below():
    """Either half of the floor is enough: a large box already down to 300 MB is
    in exactly the trouble the floor exists to notice."""
    v = MF.machine_floor(override=False, total_mb=16384.0, available_mb=300.0)
    assert v["below"] is True
    assert "1024" in v["reason"]


def test_a_healthy_machine_is_not_below_the_floor():
    """The mandatory twin: a floor that refused everything would be a fabricated
    failure, and would read as 'the fix works' in every small-machine test."""
    v = MF.machine_floor(override=False, total_mb=8192.0, available_mb=4096.0)
    assert v["below"] is False
    assert v["declines"] is False
    assert "8192" in v["reason"] and "4096" in v["reason"]


def test_the_override_keeps_the_measurement_and_only_changes_the_effect():
    """``below`` is a fact about the MACHINE and the override must not erase it —
    a report has to be able to say 'small AND the operator chose to run anyway'."""
    v = MF.machine_floor(override=True, total_mb=3379.0, available_mb=512.0)
    assert v["below"] is True, "the override must not rewrite the measurement"
    assert v["overridden"] is True
    assert v["declines"] is False, "the effective answer is what the override changes"


def test_the_override_is_read_from_the_documented_environment_variable(monkeypatch):
    monkeypatch.setenv(MF._OVERRIDE_ENV, "1")
    v = MF.machine_floor(total_mb=3379.0, available_mb=512.0)
    assert v["overridden"] is True and v["declines"] is False
    monkeypatch.setenv(MF._OVERRIDE_ENV, "0")
    assert MF.machine_floor(total_mb=3379.0, available_mb=512.0)["declines"] is True


def test_an_unmeasurable_machine_is_a_third_state_and_is_never_refused(monkeypatch):
    """Refusing on a measurement nobody made is the fabricated-failure mirror of
    the fabricated pass — and on a core install psutil is simply absent."""
    monkeypatch.setattr(MF, "_mem_reading", lambda: {"total_mb": None, "available_mb": None})
    v = MF.machine_floor(override=False)
    assert v["below"] is None, "unmeasurable must not collapse into False"
    assert v["declines"] is False
    assert "could not be read" in v["reason"]


def test_a_partial_reading_still_judges_on_what_it_has(monkeypatch):
    """One readable half is evidence; discarding it would decline less on exactly
    the machines that can least afford the scan."""
    monkeypatch.setattr(MF, "_mem_reading", lambda: {"total_mb": 3379.0, "available_mb": None})
    v = MF.machine_floor(override=False)
    assert v["below"] is True
    assert "unreadable available" in v["reason"]


# --------------------------------------------------------------------------- #
# The need estimate.
# --------------------------------------------------------------------------- #
def test_the_need_estimate_is_linear_in_the_article_count():
    """The measured shape: a fixed cache + overhead plus a per-article term."""
    base = MF.scan_need_mb(0)
    assert base == pytest.approx(MF._SCAN_CACHE_MB + MF._SCAN_HEADROOM_MB, abs=0.2)
    a, b = MF.scan_need_mb(100_000), MF.scan_need_mb(200_000)
    assert (b - base) == pytest.approx(2 * (a - base), rel=0.01)


def test_the_need_estimate_reproduces_the_field_machines_arithmetic():
    """~305 MB at ~123k articles — the figure the crash analysis derived
    independently. If this drifts, the constant moved and the reason must say so.
    """
    assert MF.scan_need_mb(123_000) == pytest.approx(305.0, abs=2.0)


def test_the_need_method_states_every_term_it_used():
    """A published derivation must show the work it did — a reader who divides
    must land on the printed number."""
    b = MF.scan_budget(10_000, override=False, total_mb=8192.0, available_mb=4096.0)
    m = b["need_method"]
    assert "64" in m and "1200" in m and "10000" in m and "100" in m
    assert MF.scan_need_mb(10_000) == pytest.approx(
        MF._SCAN_CACHE_MB + (10_000 * MF._BYTES_PER_ARTICLE) / (1024 * 1024)
        + MF._SCAN_HEADROOM_MB,
        abs=0.2,
    )


def test_an_unmeasurable_available_makes_affordability_a_third_state(monkeypatch):
    monkeypatch.setattr(MF, "_mem_reading", lambda: {"total_mb": None, "available_mb": None})
    b = MF.scan_budget(1000, override=False)
    assert b["affordable"] is None, "'we could not tell' is not 'no'"
    assert "skipped" not in b


def test_the_decline_payload_carries_the_two_numbers_it_is_refusing_on():
    b = MF.scan_budget(123_000, override=False, total_mb=3379.0, available_mb=512.0)
    assert b["skipped"] == "memory"
    assert b["available_mb"] == 512.0
    assert b["need_mb"] > 0


def test_a_healthy_machine_gets_no_skipped_key():
    b = MF.scan_budget(123_000, override=False, total_mb=8192.0, available_mb=4096.0)
    assert "skipped" not in b, "a healthy machine must not carry a refusal"


# --------------------------------------------------------------------------- #
# The wiring.
# --------------------------------------------------------------------------- #
def test_the_qualification_pass_declines_before_it_spends_any_network(monkeypatch):
    """Gated at the ONE place the whole-corpus scan is reached, and BEFORE the
    trial fetches — spending Tor bandwidth on evidence we have already decided
    not to judge would be the worst of both."""
    import src.catalog.qualification as Q

    fetched: list[object] = []
    monkeypatch.setattr(Q, "_corpus_articles", lambda _s: 123_000)
    monkeypatch.setattr(
        Q, "scan_budget",
        lambda n, **kw: MF.scan_budget(n, override=False, total_mb=3379.0, available_mb=100.0),
    )
    monkeypatch.setattr(Q, "trial_fetch", lambda *a, **k: fetched.append(a))
    monkeypatch.setattr(Q, "select_unqualified", lambda *a, **k: pytest.fail(
        "the pass selected candidates after declining"))

    out = Q.run_qualification_pass(object(), object(), per_pass=5)
    assert out["skipped"] == "memory"
    assert out["evaluated"] == 0
    assert out["need_mb"] > 0 and "available_mb" in out
    assert out["override_env"] == MF._OVERRIDE_ENV
    assert fetched == [], "no network may be spent on a declined pass"


def test_a_healthy_machine_still_runs_the_qualification_pass(monkeypatch):
    """The twin that keeps the gate from becoming an off switch."""
    import src.catalog.qualification as Q

    monkeypatch.setattr(Q, "_corpus_articles", lambda _s: 1000)
    monkeypatch.setattr(
        Q, "scan_budget",
        lambda n, **kw: MF.scan_budget(n, override=False, total_mb=16384.0, available_mb=8192.0),
    )
    reached: list[int] = []

    def _sel(*a, **k):
        reached.append(1)
        return []

    monkeypatch.setattr(Q, "select_unqualified", _sel)
    monkeypatch.setattr(Q, "select_due_disqualified", lambda *a, **k: [])
    out = Q.run_qualification_pass(object(), None, per_pass=5)
    assert reached, "a healthy machine must reach the selection"
    assert "skipped" not in out


def test_the_fan_out_is_capped_below_the_floor():
    """Behavioural, not a source grep: drive the real policy."""
    w, v = MF.capped_workers(50, override=False, total_mb=3379.0, available_mb=512.0)
    assert w == MF.FLOOR_MAX_WORKERS
    assert v["declines"] is True


def test_the_fan_out_is_untouched_above_the_floor():
    """The twin: a cap that fired everywhere would be a silent throughput loss on
    every healthy machine, and every below-the-floor test would still pass."""
    w, v = MF.capped_workers(50, override=False, total_mb=16384.0, available_mb=8192.0)
    assert w == 50 and v["declines"] is False


def test_the_override_lifts_the_fan_out_cap_too():
    w, _ = MF.capped_workers(50, override=True, total_mb=3379.0, available_mb=512.0)
    assert w == 50, "the documented override must lift every half of the floor"


def test_a_fan_out_already_under_the_cap_is_never_raised():
    """The cap is a ceiling, never a target: an operator who chose 2 keeps 2."""
    w, _ = MF.capped_workers(2, override=False, total_mb=3379.0, available_mb=512.0)
    assert w == 2


def test_the_runner_uses_the_shared_policy_and_never_rewrites_the_setting():
    """One source assertion, scoped to the runner's own w_max block: the cap must
    come from the shared helper (so it cannot drift from the floor) and the
    operator's stored setting must never be written back."""
    from src.scheduler import runner

    body = Path(runner.__file__).read_text(encoding="utf-8")
    code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
    assert "capped_workers" in code, "the runner must use the shared cap policy"
    assert "settings.collect_parallelism =" not in code, (
        "the operator's stored setting must never be rewritten"
    )


def _resource_limits_set(tree: ast.AST) -> list[str]:
    """The resource each ``setrlimit`` / ``prlimit`` call in ``tree`` sets, as the source writes it."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
        if name == "setrlimit" and node.args:
            found.append(ast.unparse(node.args[0]))
        elif name == "prlimit" and len(node.args) > 1:
            found.append(ast.unparse(node.args[1]))
    return found


# Scripts that run only as their own child process, each with the one module that starts it, by its path; see below.
_CHILD_SCRIPTS = {"ingest/pdf_child.py": "ingest/pdf.py", "ingest/feed_child.py": "ingest/feed_reader.py"}


def _brings_in_the_child(rel: str, tree: ast.AST, script: str = "ingest/pdf_child.py") -> list[str]:
    """Where a module under src could load the child script into its own process. Three rules, read from the
    syntax tree: no import of it in any form (absolute, relative, several on one line, bracketed); no string that
    names it outside a docstring, so no loader (importlib, runpy, exec, a file loader) can be handed its name
    or path, by position, keyword or variable; and its path ``_CHILD_SCRIPT`` is used only by the parent, and
    there only as an item of the argument list ``Popen`` starts the new process with (the file name only inside
    that path's one assignment). A name built at run time, or a loop importing every module of a package, is
    beyond a source check; the child also sets its limits only when run as a script, never when imported."""
    name, parent = Path(script).stem, _CHILD_SCRIPTS[script]
    docstrings = {
        id(body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and (body := node.body) and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
    }
    # The parent's two allowed uses: the literal file name inside the one assignment of ``_CHILD_SCRIPT``,
    # and the path as an item of the argument list that is the first argument of ``Popen``.
    in_definition = {
        id(sub)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_CHILD_SCRIPT" for t in node.targets)
        for sub in ast.walk(node)
    }
    in_argv = {
        id(e)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) == "Popen"
        and node.args and isinstance(node.args[0], ast.List)
        for e in node.args[0].elts
    }
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"line {node.lineno}" for a in node.names if a.name.split(".")[-1] == name]
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[-1] == name or any(a.name in {name, "*", "_CHILD_SCRIPT"} for a in node.names):
                found.append(f"line {node.lineno}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and name in node.value:
            if id(node) not in docstrings and not (rel == parent and id(node) in in_definition):
                found.append(f"line {node.lineno}")
        elif isinstance(node, (ast.Name, ast.Attribute)) and (node.id if isinstance(node, ast.Name) else node.attr) == "_CHILD_SCRIPT":
            defined = isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) in in_definition
            if rel not in _CHILD_SCRIPTS.values() or not (defined or id(node) in in_argv):
                found.append(f"line {node.lineno}")
    return found


def test_the_child_script_is_never_imported_by_the_app():
    """The exception above holds only while the child script stays out of the app process: no module under src
    may import it or load it by name (the parent runs it by path, as its own process)."""
    importers = {}
    for p in _SRC.rglob("*.py"):
        rel = p.relative_to(_SRC).as_posix()
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for script in _CHILD_SCRIPTS:
            if rel != script and (hits := _brings_in_the_child(rel, tree, script)):
                importers[(rel, script)] = hits
    assert not importers, importers


@pytest.mark.parametrize(
    "rel, code",
    [
        ("ingest/x.py", "import src.ingest.pdf_child"),
        ("ingest/x.py", "import os, src.ingest.pdf_child as c"),
        ("ingest/x.py", "x = 1; import src.ingest.pdf_child"),
        ("ingest/x.py", "from src.ingest import (\n    pdf,\n    pdf_child,\n)"),
        ("ingest/x.py", "from src.ingest.pdf_child import main"),
        ("ingest/x.py", "from . import pdf_child"),
        ("ingest/x.py", "from . import *"),
        ("ingest/x.py", "from .pdf_child import main"),
        ("api/x.py", "from ..ingest import pdf_child"),
        ("api/x.py", "from ..ingest.pdf_child import main"),
        ("api/x.py", "from src.ingest.pdf import _CHILD_SCRIPT as P"),
        ("ingest/x.py", "importlib.import_module('src.ingest.pdf_child')"),
        ("ingest/x.py", "importlib.import_module(name='src.ingest.' + 'pdf_child')"),
        ("ingest/x.py", "__import__('src.ingest', fromlist=['pdf_child'])"),
        ("ingest/x.py", "exec(open('src/ingest/pdf_child.py').read())"),
        ("ingest/x.py", "NAME = 'pdf_child'"),
        ("ingest/pdf.py", "runpy.run_path(_CHILD_SCRIPT, run_name='__main__')"),
        ("ingest/pdf.py", "runpy.run_path(path_name=_CHILD_SCRIPT)"),
        ("ingest/pdf.py", "SourceFileLoader('c', _CHILD_SCRIPT).load_module()"),
        ("ingest/pdf.py", "path = _CHILD_SCRIPT"),
        ("ingest/pdf.py", "x = 'src.ingest.pdf_child'"),
        ("ingest/pdf.py", "exec(open(os.path.join(HERE, 'pdf_child.py')).read())"),
        ("ingest/pdf.py", "P = os.path.join(HERE, 'pdf_child.py')"),
        ("ingest/pdf.py", "runpy.run_path([_CHILD_SCRIPT][0])"),
        ("ingest/pdf.py", "runpy.run_path(*[_CHILD_SCRIPT])"),
        ("api/x.py", "from src.ingest import pdf\nrunpy.run_path(pdf._CHILD_SCRIPT)"),
        ("api/x.py", "subprocess.Popen([sys.executable, _CHILD_SCRIPT])"),
    ],
)
def test_the_child_import_check_sees_every_form(rel, code):
    """The check above is only worth its exception if it sees the child loaded however that is written."""
    assert _brings_in_the_child(rel, ast.parse(code)), code


def test_the_child_import_check_lets_the_parent_start_it_and_name_it_in_prose():
    """What the parent does today passes: the path built from the file name, used in the argument list."""
    code = (
        '"""Runs ``pdf_child.py``."""\n'
        '_CHILD_SCRIPT = os.path.join(os.path.dirname(__file__), "pdf_child.py")\n'
        'subprocess.Popen([sys.executable, "-I", "-S", _CHILD_SCRIPT])\n'
    )
    assert _brings_in_the_child("ingest/pdf.py", ast.parse(code)) == []


_MAP_CHILD = "osm/block_child.py"
#: The limits a module may set, by module. The map reader's bind only the child process it runs in.
_LIMITS_ALLOWED = {
    "monitoring/core_guard.py": {"resource.RLIMIT_CORE"},
    _MAP_CHILD: {"resource.RLIMIT_CORE", "resource.RLIMIT_CPU", "resource.RLIMIT_DATA"},
}
_MAP_CONSTANTS = {"ANSWER_LIMIT", "NODE", "RELATION", "STRUCTURAL", "WAY"}


def _takes_more_than_constants(tree: ast.AST) -> list[str]:
    """Where a module takes anything but the shared constants from the map reader's script, by any form of import."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[-1] == "block_child" for a in node.names):
            found.append(f"line {node.lineno}")
        elif isinstance(node, ast.ImportFrom):
            names = {a.name for a in node.names}
            if "block_child" in names or ((node.module or "").split(".")[-1] == "block_child" and not names <= _MAP_CONSTANTS):
                found.append(f"line {node.lineno}")
    return found


def test_the_map_readers_limits_can_only_bind_its_own_process():
    """``guard`` sets the limits: it is called in ``main`` alone, ``main`` only when the file runs as a script, and no
    module of the app takes either."""
    tree = ast.parse((_SRC / _MAP_CHILD).read_text(encoding="utf-8"))
    where: dict[str, list[str]] = {"guard": [], "main": []}
    for top in tree.body:
        for node in ast.walk(top):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in where:
                where[node.id].append(getattr(top, "name", ast.unparse(top.test) if isinstance(top, ast.If) else type(top).__name__))
    assert where == {"guard": ["main"], "main": ["__name__ == '__main__'"]}
    takers = {
        rel: hits
        for p in _SRC.rglob("*.py")
        if (rel := p.relative_to(_SRC).as_posix()) != _MAP_CHILD and (hits := _takes_more_than_constants(ast.parse(p.read_text(encoding="utf-8"))))
    }
    assert not takers, takers


@pytest.mark.parametrize("code, taken", [
    ("from src.osm.block_child import guard", True), ("from src.osm import block_child", True), ("import src.osm.block_child as c", True),
    ("from .block_child import *", True), ("from src.osm.block_child import NODE, WAY", False),
])
def test_the_check_on_the_map_reader_sees_every_form_of_import(code, taken):
    assert bool(_takes_more_than_constants(ast.parse(code))) is taken


def test_no_code_path_imposes_an_address_space_rlimit():
    """A self-imposed RLIMIT_AS is a FALSE ceiling: DuckDB and numpy reserve
    virtual space far above RSS, so it raises MemoryError in unrelated code long
    before the process is actually large. The cgroup (S1.5) is the real one.

    The ONE resource limit the app process sets is RLIMIT_CORE, in ``src/monitoring/core_guard.py``: a core dump
    of an unlocked process holds the passphrase, so a crash must not write one. Every other limit, set under any
    name, is refused here, so a cap on memory cannot arrive as ``prlimit`` or through a constant that is not
    spelled ``RLIMIT_AS``.

    The three exceptions never run in the app process. ``src/ingest/pdf_child.py`` (row 1276, R1125) and
    ``src/ingest/feed_child.py`` (row 1341) are the scripts of separate ``python -I -S`` children that read
    untrusted PDFs with pypdf, and feeds with feedparser, and nothing else. They cap their own memory (and the
    first its CPU time) so one file cannot exhaust the machine. There the cap is the point, and it binds only them.

    ``src/osm/block_child.py`` (row 1365) is the same kind of child for one downloaded map file, and caps core dumps,
    processor time and PRIVATE memory (``RLIMIT_DATA``, never the address space). Its parent does import a few constants from it, so the
    test below holds that nothing but the script's own ``main`` can set those limits.
    """
    offenders = []
    for path in _SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(_SRC).as_posix()
        if rel in _CHILD_SCRIPTS:
            continue
        # comment-stripped: the explanation of why this is absent necessarily
        # names the thing it forbids.
        code = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
        )
        if "RLIMIT_AS" in code:
            offenders.append(f"{rel}: names RLIMIT_AS")
        if "setrlimit" not in code and "prlimit" not in code:
            continue
        for resource in _resource_limits_set(ast.parse(text)):
            if resource not in _LIMITS_ALLOWED.get(rel, ()):
                offenders.append(f"{rel}: sets {resource}")
    assert not offenders, f"an address-space cap is a false ceiling: {offenders}"


def test_the_core_limit_is_set_where_the_guard_sets_it_and_nowhere_else():
    """The other half of the narrowed rule above: ``core_guard`` does set RLIMIT_CORE, so a refactor that moves the
    call elsewhere (or drops it) is seen here and not only in the guard's own tests."""
    text = (_SRC / "monitoring" / "core_guard.py").read_text(encoding="utf-8")
    assert _resource_limits_set(ast.parse(text)) == ["resource.RLIMIT_CORE"]


# --------------------------------------------------------------------------- #
# The visible caveat (the ruling's "never a hard block, always stated" half).
# --------------------------------------------------------------------------- #
def test_the_verdict_rides_every_scheduler_response():
    """Behavioural: the caveat must reach the collection state without a second
    poll the UI might never make — the same reason ``online`` rides it."""
    from src.api.scheduler import _status_payload

    mf = _status_payload()["machine_floor"]
    assert set(mf) >= {"below", "overridden", "declines", "available_mb", "reason", "caveat"}


def test_the_caveat_strings_are_keyed_in_every_locale():
    """Both halves ship x12. The FRAME is a template (the numbers are data): a
    sentence with the numbers welded in could never be keyed at all."""
    import json

    frame = "Limited memory: {available} MB free of {total} MB."
    root = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
    assert frame in read_static("app-sources.js"), (
        "the frame must be the string the renderer passes to tf()"
    )

    locales = sorted(p for p in root.glob("*.json"))
    assert len(locales) == 12, f"expected 12 locales, found {len(locales)}"
    for p in locales:
        m = json.loads(p.read_text(encoding="utf-8"))
        assert frame in m, f"{p.name} is missing the memory-floor frame"
        # the frame's holes must survive translation, or the reader sees "{total}"
        assert "{available}" in m[frame] and "{total}" in m[frame], (
            f"{p.name} dropped a placeholder from the frame"
        )


def test_the_caveat_is_hidden_only_when_the_machine_is_above_the_floor():
    """Source-scoped to the renderer: it must key on the EFFECTIVE answer, so an
    overridden machine (which is still below) stops warning about a pause that is
    no longer happening.

    Sliced through ``js_source_helper`` rather than by hand: a hand-rolled
    ``index()`` slice is exactly the over-run this repo has a ratchet against.
    """
    from tests.js_source_helper import function_body, strip_comments

    code = strip_comments(function_body(read_static("app-sources.js"), "renderMachineFloor"))
    assert "mf.declines" in code, "the caveat must key on the effective answer"
    assert "mf.below" not in code, (
        "keying on `below` would keep warning after the operator overrode it"
    )
    assert "!mf ||" in code, "an older server (no verdict) must say nothing, not warn"


# --------------------------------------------------------------------------- #
# S1.5 — the manual states the one ceiling that actually works.
# --------------------------------------------------------------------------- #
def test_the_manual_documents_the_cgroup_ceiling_and_why_a_self_cap_is_not_one():
    """docs<->app reciprocity: the ruling's second half is a documentation
    deliverable, so its absence is a failing test rather than a forgotten note."""
    man = (Path(__file__).resolve().parents[1] / "docs" / "USER_MANUAL.md").read_text(
        encoding="utf-8"
    )
    assert "systemd-run" in man and "MemoryMax" in man, "the real ceiling must be documented"
    assert "MemorySwapMax" in man, (
        "without it the app can still swap the machine into a crawl before the limit"
    )
    # the honest cost, both directions
    assert "the app is killed" in man
    assert "RLIMIT_RSS" in man and "RLIMIT_AS" in man, (
        "the manual must say WHY a self-imposed cap is not a ceiling"
    )
    assert MF._OVERRIDE_ENV in man, "the documented override must be in the manual"
