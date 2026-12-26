"""
Global test isolation (audit finding F-004).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``src.database.session`` computes ``DATA_DIR`` / ``DATABASE_URL`` from ``OO_DATA_DIR``
at *import* time, and the engine is a module singleton. pytest imports this conftest
before any test module imports ``src.*``, so setting ``OO_DATA_DIR`` here — to an
ephemeral directory — binds every on-disk artifact (SQLite DB, keys, caches, custody
log) under that throwaway dir instead of the working-tree ``data/``. This keeps the
suite hermetic (no repository pollution) and order-independent.

``setdefault`` is used so an explicit ``OO_DATA_DIR`` (CI, or an operator running a
specific scenario) still wins, and per-test ``monkeypatch.setenv`` continues to override
for the JSON-file state that is read at runtime.
"""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import time
import weakref
from pathlib import Path

_ISOLATED = tempfile.mkdtemp(prefix="oo-tests-")
# Audit finding 2026-07-17: this directory backs SQLite DBs, keys, caches, and
# custody logs for the WHOLE test session and was never cleaned up -- every pytest
# invocation left a fresh oo-tests-* directory behind (accumulating in the OS temp
# dir across CI runs / local dev). atexit fires at interpreter shutdown regardless
# of which pytest hooks ran, so this cleans up even if the suite is interrupted.
# ignore_errors=True: a stray open handle (e.g. a not-yet-closed sqlite3 connection
# at shutdown) must never turn cleanup into a crash on the way out.
atexit.register(shutil.rmtree, _ISOLATED, ignore_errors=True)
# pytest-xdist workers INHERIT the controller's environment, so the `setdefault` below would hand every worker the CONTROLLER's directory: the
# workers then share one database, one `app_errors.jsonl`, one `data/` (measured 2026-10-16: `pytest -n 4 tests/test_restore_timing_instrumentation.py`
# failed on `logs/app_errors.jsonl: sha256 mismatch`, another worker having appended to it while a backup was being verified). The controller
# records the directory it chose as ITS default; a worker that finds exactly that value replaces it with its own. A directory the operator chose
# explicitly (CI, a specific scenario) is a different value and is left alone.
# Row 218: the same holds for a pytest that a TEST starts in a child process (tests/test_search_advanced_fixture_order.py passes its whole
# environment on). The mark was set by the controller only, so a worker's child found the WORKER's directory, not the mark, and ran the
# app's boot on that worker's live database from a second process: eleven files appeared in it, the database among them, and on macOS the
# worker's later tests failed with "disk I/O error" on every new connection. Every process now marks the directory it made its own, and
# any process that inherits a marked directory takes its own, whether it is a worker or a child.
_DEFAULT_MARK = "OO_TESTS_DEFAULT_DATA_DIR"
# The directory the process that started this one marked as its own (the controller's for a worker, the test process's for a child), or
# None; tests/test_xdist_workers_get_their_own_data_dir.py compares against it, since the variable itself now names this process's own.
_PARENT_DATA_DIR = os.environ.get(_DEFAULT_MARK)
if os.environ.get("OO_DATA_DIR") and os.environ.get("OO_DATA_DIR") == os.environ.get(_DEFAULT_MARK):
    os.environ["OO_DATA_DIR"] = _ISOLATED
os.environ.setdefault("OO_DATA_DIR", _ISOLATED)
# Row 1238: the app's log folder, this process's own (never the real ``audit/``, which a panic wipe a test makes would otherwise
# overwrite and remove, and never a folder another worker writes): a sibling of the data folder, never inside it (a data-folder
# count would then include the logs). A child a test starts inherits it, so its wipe reaches this one too.
_AUDIT = tempfile.mkdtemp(prefix="oo-tests-audit-")
atexit.register(shutil.rmtree, _AUDIT, ignore_errors=True)
os.environ["OO_AUDIT_DIR"] = _AUDIT
# and the folder the wipe also reaches when the logs were moved (the install folder's ``audit/``, where earlier versions wrote):
# the same one, so no test reaches a developer's real logs there either
os.environ["OO_AUDIT_EARLIER_DIR"] = _AUDIT
if os.environ["OO_DATA_DIR"] == _ISOLATED:
    os.environ[_DEFAULT_MARK] = _ISOLATED
# The directory this process was started on. ``src.database.session`` binds its engine to ``OO_DATA_DIR`` at its first import, so
# ``_engine_binds_to_the_suite_directory`` below compares what it bound to against THIS, not against the variable (a test moves that).
_SUITE_DATA_DIR = os.environ["OO_DATA_DIR"]
# Starlette's TestClient stamps ``Host: testserver`` on every request. The app does not serve that name by default (a name nobody owns
# is a DNS-rebinding target on a LAN, R226), so the suite lists it the way an operator lists a name: ``OO_ALLOWED_HOSTS`` is read per
# request (an operator's own value in the shell is kept and ``testserver`` added to it), a test that sets it replaces this value, and
# ``tests/test_host_header_guard.py`` pins the app refusing the name without it.
os.environ["OO_ALLOWED_HOSTS"] = ",".join(x for x in (os.environ.get("OO_ALLOWED_HOSTS", ""), "testserver") if x)
# Row 1078 (R1037): the app refuses every POST, PUT, PATCH and DELETE that does not carry its per-start action token. The app's
# pages add it (/static/oo-token.js), a local program reads it from GET /api/legal/action-token; the suite's TestClient carries it
# as a default header, which a request's own headers can replace and a test can remove (``client.headers.pop``).
# tests/test_action_token_every_route_row1078.py removes it and pins that every state-changing route then refuses.
def _install_action_token_default() -> None:
    from starlette.testclient import TestClient as _TC

    import src.api.action_token as _action_token

    if getattr(_TC.__init__, "_oo_action_token", False):
        return
    original = _TC.__init__

    def __init__(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.headers.setdefault(_action_token.ACTION_TOKEN_HEADER, _action_token.token())

    __init__._oo_action_token = True  # type: ignore[attr-defined]
    _TC.__init__ = __init__  # type: ignore[method-assign]


_install_action_token_default()
# Never autostart the background scraper thread during tests.
os.environ.setdefault("OO_NO_SCHEDULER", "1")
# R830 (row 408 PR 3): a restore queues its new articles for a background screening worker; a test that drives a restore must not
# acquire that thread writing behind its back. Tests of the worker call it directly.
os.environ.setdefault("OO_SCREENING_AUTOSTART", "0")
# Never start the offline-maintenance timer either: the boot-upkeep tests that unset
# OO_NO_SCHEDULER would otherwise leave a daemon that runs real maintenance against
# whatever test database is current 180 s later, in the middle of the suite.
os.environ.setdefault("OO_OFFLINE_MAINTENANCE", "0")
# Row 1093: the search top-list builder thread is not started by a test's lifespan or deferred startup (tests call
# fts_top.Builder directly), for the same reason.
os.environ.setdefault("OO_SEARCH_TOP_AUTOSTART", "0")
# Never START a real Ollama/vLLM server during tests. A sweep's failure path now asks
# the activation layer to bring its backend back up (field report 2026-08-04), which is
# right in production and would spawn a daemon here on any machine that HAS one
# installed -- a suite must not leave servers behind. Production default is ON.
os.environ.setdefault("OO_LLM_AUTOSTART", "0")
# ...and never STOP one either. The coordinator lane now gives the GPU back when it
# ends (field report 2026-08-13: a finished sweep left several GB held), which on vLLM
# means stopping the server. Symmetric to the line above and for the same reason: a
# test that drives the lane must not reach out and shut down a developer's own backend.
# Production default is ON.
os.environ.setdefault("OO_LLM_AUTORELEASE", "0")
# The storage guard (WAL pinned / drive nearly full) samples the REAL drive and runs a
# supervisor thread: on a developer's nearly full disk it would pause collection tests, and
# a supervisor that outlived its test would keep sampling into the next one. Off for the
# suite; tests/test_storage_guard.py turns it back on for itself, with injected readings.
os.environ.setdefault("OO_STORAGE_GUARD", "0")
# The boot repair of qualification inversions writes to the corpus at every deferred startup;
# a test that boots the app must not have that as a side effect. tests/test_qualification_auto_repair.py
# turns it back on for itself.
os.environ.setdefault("OO_QUALIFICATION_AUTO_REPAIR", "0")
# Never auto-seed the ~3,200-source production catalog during tests. The seed moved
# into run_deferred_startup on 2026-06-18, so it now fires on EVERY TestClient-context
# lifespan -- slow, non-hermetic, and its auto-increment Source ids collide with tests
# that pin ids (e.g. the convergence endpoint test). Tests that need the catalog call
# the seeder directly; one that wants the lifespan seed can still set OO_AUTOSEED=1.
os.environ.setdefault("OO_AUTOSEED", "0")
# The suite runs on an EXPLICIT plaintext store (the ruled opt-out); the
# SQLCipher paths are exercised by tests/test_sqlcipher.py with their own
# passphrases and data dirs.
os.environ.setdefault("OO_DB_PLAINTEXT", "1")
# A settings write (kv_set_json / kv_delete) entered by a thread that holds the single-writer gate raises: the suite itself finds every
# caller that breaks the contract in kv_set_json's docstring (lock order: a restore's settings hold, then the gate, never the reverse).
os.environ.setdefault("OO_KV_STRICT_GATE_ORDER", "1")

# --- Optional-extra test isolation (findings TEST-06 + OO-D15-005) ----------- #
# The analysis/nlp extras (numpy/scipy/pandas/scikit-learn/statsmodels/networkx/
# vaderSentiment/spaCy) are optional. The app boots fine without them (the
# analysis/commodity/keyword routers are simply not mounted -- see the optional
# try/except in src/api/_wiring.py:wire()), so a core-only install
# (`pip install -e '.[dev]'`) MUST yield a green suite. Two failure modes:
#   (1) a test module imports an extra at COLLECTION time -> hard ImportError;
#   (2) a test exercises an analysis router that isn't mounted -> 404 failures.
# We skip-collect the affected modules rather than letting them error/fail.
#
# (1) is now handled GENERICALLY: any test_*.py that directly imports a MISSING
#     extra is auto-ignored, so a future statsmodels/sklearn/networkx/spaCy test
#     needs no manual list edit. The prior probe checked only numpy/scipy/pandas
#     against a hand-maintained list, so such a test would have hard-errored.
# (2) keeps an explicit list, since a router-404 is a runtime failure no import
#     scanner can see.
_EXTRA_MODULES = (
    "numpy",
    "scipy",
    "pandas",
    "sklearn",
    "statsmodels",
    "networkx",
    "spacy",
    "vaderSentiment",
)
_MISSING_EXTRAS = {_m for _m in _EXTRA_MODULES if importlib.util.find_spec(_m) is None}
# The analysis routers need the numpy/scipy/pandas core of the [analysis] extra.
ANALYSIS_AVAILABLE = not ({"numpy", "scipy", "pandas"} & _MISSING_EXTRAS)

# (2) Router-dependent modules: green only with the analysis routers mounted.
_ROUTER_DEPENDENT = [
    "test_awareness.py",
    "test_commodity.py",
    "test_commodity_csv.py",
    "test_confidence_intervals.py",
    "test_statistical_tests.py",
    "test_analysis_api.py",
    "test_csv_feeds.py",
    "test_workflow_integration.py",
    "test_framing_keywords_api.py",
]

collect_ignore: list[str] = []
if not ANALYSIS_AVAILABLE:
    collect_ignore.extend(_ROUTER_DEPENDENT)
# (1) Generic import-error guard: ignore any test file that directly imports an
# extra we do not have installed.
if _MISSING_EXTRAS:
    import re as _re
    from pathlib import Path as _Path

    _extra_import = _re.compile(
        r"^\s*(?:import|from)\s+(" + "|".join(_re.escape(_m) for _m in _EXTRA_MODULES) + r")\b",
        _re.MULTILINE,
    )
    for _f in sorted(_Path(__file__).parent.glob("test_*.py")):
        try:
            _src = _f.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - unreadable file
            continue
        if (set(_extra_import.findall(_src)) & _MISSING_EXTRAS) and _f.name not in collect_ignore:
            collect_ignore.append(_f.name)


import pytest  # noqa: E402 - must follow the OO_DATA_DIR/plaintext env setup above

# Bind the app's engine to the suite's directory NOW, before any test body can move ``OO_DATA_DIR``: ``src.database.session`` binds at its
# first import and never again, and a full run gets this by accident (collection imports it at module level) while a selection does not.
# After every env default the session reads, before the first fixture. ``_engine_binds_to_the_suite_directory`` below is the net.
import src.database.session  # noqa: E402, F401 - imported for its binding


@pytest.fixture(autouse=True, scope="session")
def _the_test_process_is_not_held_to_a_core_limit_and_no_filter_is_put_in_front_of_what_it_captures():
    """``src/monitoring/core_guard.py`` holds a process that holds a passphrase to a core limit of 1, for good (a limit is
    only ever lowered), and ``connect.set_passphrase`` calls it: hundreds of tests set a throwaway passphrase, so the first
    would lower the limit of the pytest process and of every child it starts after. A crash of the suite would then leave no
    core to debug, and ``tests/test_core_guard.py`` could not start a child from a known limit. The real guard is exercised
    there, in child processes and against a fake kernel; the rest of the suite runs with the function stubbed to a read.

    The same for the filter. ``secret_scrub.protect_new_handlers``, which ``errorlog.install`` reaches at every app startup a
    test makes, would put a passphrase filter in front of every handler built after it, and ``protect_handlers``, which the
    same call makes (and ``guard_process``, which every place that holds a passphrase makes), in front of every handler that
    exists: pytest's own capture handlers (``caplog``, the report sections, the live log and the log file) are on the root
    logger while a test runs, and the first test to start the error journal would leave the filter on them. A test that
    asserts a passphrase is NOT in what it captured would then pass because the filter took it out and not because the code
    under test did, and one that makes the process's passphrases unreadable would capture the filter's fixed line in place of
    the words it asserts on (three tests did, in a full run). So the first is stubbed, and ``protect_handler`` leaves a handler
    of pytest's alone and marks it as one that scrubs its own records, whichever of them this version of pytest builds and
    whenever (this version keeps its four for the session; one that builds new ones for each test phase is covered too).
    ``tests/test_secret_filter.py`` runs the real hook, in this process and in a child, and protects handlers of its own."""
    from src.monitoring import core_guard, secret_scrub

    protect = secret_scrub.protect_handler

    def protect_handler(handler):
        if type(handler).__module__.startswith("_pytest."):
            setattr(handler, secret_scrub.SCRUBS_ITS_OWN_RECORDS, True)
            return handler
        return protect(handler)

    patch = pytest.MonkeyPatch()
    patch.setattr(core_guard, "engage", lambda *, strict=False: core_guard.status())
    patch.setattr(secret_scrub, "protect_new_handlers", lambda: None)
    patch.setattr(secret_scrub, "protect_handler", protect_handler)
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def _engine_binds_to_the_suite_directory(request):
    """The test that imports ``src.database.session`` FIRST must do it while ``OO_DATA_DIR`` is still the suite's directory.

    The session binds its engine (and ``DATA_DIR``) to the variable once, at that import, while the settings store reads the variable
    on every call. A test that moves the variable to its ``tmp_path`` and then imports ``src.api.main`` (or anything that reaches the
    session) in a run where nothing imported it earlier binds the engine to its own tmp_path for the rest of the process: the app then
    stamps and reads one store while ``store_form()`` reads another, and a LATER test fails on a value it never touched (measured
    2026-10-17: ``tests/test_init_steps.py`` before ``tests/test_country_migration.py`` read the country form as alpha-2 in a store the
    app had stamped alpha-3). A full run is safe by accident, since collection imports the session at module level before any test
    body; a selection is not. This fails the test that bound it, by name, at its own teardown, and says what to do.

    Only the FIRST binding is looked at (a later test cannot move it), and a run where the module was imported before the test began
    (collection, an earlier test, the guard itself) costs one dictionary lookup."""
    already = "src.database.session" in sys.modules
    yield
    if already:
        return
    session = sys.modules.get("src.database.session")
    if session is None:
        return
    from pathlib import Path

    bound = Path(str(session.DATA_DIR)).resolve()
    if bound != Path(_SUITE_DATA_DIR).resolve():
        raise AssertionError(
            f"{request.node.nodeid} imported src.database.session while OO_DATA_DIR pointed away from the suite's directory, so the "
            f"process's engine is bound to {bound} for good (the suite's is {_SUITE_DATA_DIR}). Import src.database.session (or "
            "src.api.main) BEFORE moving OO_DATA_DIR, in a module-level import or in the fixture that sets it."
        )


@pytest.fixture(autouse=True)
def _clear_network_kill_switch():
    """The kill switch is process-global by design (a real kill switch); tests
    that hit /api/scheduler/stop would otherwise poison every later fetch test.

    The crossed-online DECISION is the same kind of state and is reset with it. In
    production it is per-PROCESS and therefore per-boot: one operator, one decision,
    and a slow background upkeep must not revoke it. In a test process, many tests
    act as the operator -- test_network_mode_toggle_endpoints POSTs the go-online
    endpoint, scheduler tests POST start and run-now -- so without this reset the
    first of them latches the flag for the whole session and the boot-engages-
    airplane test can never see a FRESH boot, which is the only thing it asks about.

    This resets a genuine operator action, not a mechanism: ``clear_kill_switch``
    deliberately does not set the flag (see its docstring), so nothing here is
    papering over a primitive that records decisions it should not.
    """
    from src.ingest import _reset_crossed_online_for_tests, clear_kill_switch

    clear_kill_switch()
    _reset_crossed_online_for_tests()
    yield
    # Row 1337: a wipe ends the child processes on a thread of its own, once more after its answer, and lets no new one start in this process:
    # let the first finish here rather than in the next test, and take the second back.
    lanes = sys.modules.get("src.api.control_lane")
    if not hasattr(lanes, "_AT_ONCE"):  # another thread is importing it at this moment
        lanes = None
    try:
        if lanes is not None:
            deadline = time.monotonic() + 15
            while lanes._AT_ONCE.busy() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not lanes._AT_ONCE.busy(), "a control job of this test is still running"
    finally:  # a job that never ends fails its own test, not every one after it
        children = sys.modules.get("src.safety.children")
        if children is not None:
            children._NO_MORE.clear()
        clear_kill_switch()
        _reset_crossed_online_for_tests()


def _open_serving_gate(main: object) -> None:
    """R644's serving gate answers 503 unless a lifespan has run the loop check and airplane mode's guard is armed, and most of this
    suite drives the app through ``TestClient`` WITHOUT ``with``, which runs no lifespan. No environment setting waives the gate (R646)
    and it latches nothing (R649), so the suite puts both facts in place, the way it lists ``testserver`` in ``OO_ALLOWED_HOSTS``: it
    records the loop check (TestClient runs on the stdlib loop, which the gate still checks on every request) and arms the real guard,
    as every boot now does (R646; transparent while the kill switch is off, which the fixture above ensures).
    ``tests/test_serving_gate_r644.py`` takes both away again in its own fixture and pins the refusal."""
    main._serving_loop_checked = True  # type: ignore[attr-defined]
    if os.getenv("OO_AIRPLANE_SOCKET_GUARD", "1") != "0":
        from src.ingest.airplane import install_airplane_socket_guard

        install_airplane_socket_guard()


class _OpenServingGateOnImport:
    """Opens the gate the moment ``src.api.main`` is first imported, wherever that happens: at collection, in a fixture, or inside a
    test body (a CI job that runs a few files can import it there first; ``tests/test_map_serve.py`` did, and met the 503)."""

    def find_spec(self, name, path, target=None):  # type: ignore[no-untyped-def]
        if name != "src.api.main":
            return None
        import importlib.machinery

        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return spec
        real = spec.loader

        class _Loader(importlib.abc.Loader):
            def create_module(self, spec):  # type: ignore[no-untyped-def]
                return real.create_module(spec)

            def exec_module(self, module):  # type: ignore[no-untyped-def]
                real.exec_module(module)
                _open_serving_gate(module)

        spec.loader = _Loader()
        return spec


if "src.api.main" in sys.modules:
    _open_serving_gate(sys.modules["src.api.main"])
else:
    import importlib.abc

    sys.meta_path.insert(0, _OpenServingGateOnImport())


@pytest.fixture(autouse=True)
def _serving_gate_open_for_in_process_clients():
    """Opens it again for each test, in case a test closed it without putting it back (see ``_open_serving_gate``)."""
    main = sys.modules.get("src.api.main")
    if main is not None:
        _open_serving_gate(main)
        _no_background_open(main)
    yield
    main = sys.modules.get("src.api.main")
    if main is not None:
        _no_background_open(main)


def _no_background_open(main: object) -> None:
    """Row 1076: ``_serve`` turns the background open on for a real launch, and a test that runs ``_serve`` in this process (its server
    replaced) would leave it on, so every later lifespan would open in a thread and the opening gate would answer 503. Off per test."""
    main._BOOT_IN_BACKGROUND = False  # type: ignore[attr-defined]
    main._boot_open_state = None  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _no_proxy_password_held_over():
    """A proxy address one test gives the settings stays held for the life of the process, as it should in the app; the next test starts
    with none, so what it reads as held is its own."""
    yield
    scrub = sys.modules.get("src.monitoring.secret_scrub")
    if scrub is not None and scrub._PROXY_HELD:
        scrub._PROXY_HELD = ()
        scrub.forget_held()


@pytest.fixture(autouse=True)
def _no_feed_read_held_over():
    """Row 454: a feed read in one test (``pipeline._note_feed_read``) is the evidence that lets a no-answer failure in the NEXT test
    advance its back-off. Cleared per test, so each test says for itself whether the network was seen working."""
    pipeline = sys.modules.get("src.ingest.pipeline")
    if pipeline is not None:
        pipeline._LAST_FEED_READ_AT.clear()
        pipeline._NO_ANSWER_RUNS.clear()  # row 526: a no-answer run is per process too
        pipeline._STORE_ERROR_RUNS.clear()  # row 1049: so is a store-error run
    yield


@pytest.fixture(autouse=True)
def _no_failed_open_held_over():
    """Row 435: a ``sqlite3.connect`` that raises never reports its handle, so ``src.database.connect`` counts it as an open in
    flight for ``_AUDIT_STALE_S`` (60 s) and every reader sweep of that minute closes nothing (by design: an open that may be
    taking a lock is never raced). In one process that is the next minute of the app; in a test process it is the next tests on
    the same worker, which then see descriptors outlive their close (row 310's sweep tests, the R826 "never named" test) for a
    reason none of them made. The test that left it is the one it is cleared after; what a test does inside itself is unchanged."""
    yield
    connect = sys.modules.get("src.database.connect")
    # a test may stand a stand-in object in for the module (test_secret_scrub_floor_and_forms): only the real one holds pending opens
    lock, pending = getattr(connect, "_hdr_lock", None), getattr(connect, "_audit_pending", None)
    if lock is None or pending is None:
        return
    with lock:
        pending.clear()


@pytest.fixture()
def fake_watcher_spawn(monkeypatch, tmp_path):
    """Row 595: for a test that stands a fake in for the uninstall watcher's ``Popen``. The fake cannot answer the watcher's "on its
    own" line, so that check is taken as given (the real one is tested on a real watcher), and the watcher's private folder is made
    in the test's own folder, never left in the real temporary folder."""
    from src.safety import uninstall

    monkeypatch.setattr(uninstall, "_confirm_on_its_own", lambda proc, *a, **k: True)
    monkeypatch.setattr(uninstall, "_WATCHER_TMP_DIR", str(tmp_path))
    # the fake's stdin is no real pipe: the go is written through its own write, so a test can read it back
    monkeypatch.setattr(uninstall, "_send_go", lambda pipe: pipe.write(uninstall._GO))


@pytest.fixture(autouse=True)
def _erase_latch_reset():
    """R802: an erase latches its folder for the rest of the PROCESS (nothing writes into it or makes it again until a restart). A
    test process runs many erases, each of its own folder; this gives the next test a process that has erased nothing."""
    yield
    from src import paths

    paths._reset_erased_for_tests()
    reader = sys.modules.get("src.ingest.feed_reader")
    if reader is not None:
        reader._REFUSING = False  # a wipe that failed on the way leaves feeds refused until a restart


@pytest.fixture(autouse=True)
def _drive_pins_forgotten():
    """Row 775 (a), R812: an erase that finds its data drive absent, unidentified or changed pins that drive for the rest of the
    PROCESS (``drive_pin._FROZEN``), and every later test of the same worker is then told the drive changed (the rollup builds
    answered drive-changed: 24 failures on #2590). Any test file that makes an erase lose its drive can do it, so the pins are
    forgotten after every test here, not file by file."""
    yield
    pin = sys.modules.get("src.database.drive_pin")
    if pin is not None:
        pin._reset_for_tests()


@pytest.fixture(autouse=True)
def _segment_registry_read_reset():
    """Row 409: what the last segment registry read found (``segment_open._LAST_HAD_SEGMENTS``, ``_REGISTRY_UNREAD``) is per
    process and ``close_all`` keeps it, so after a test that opened segments the next one on the same worker would read as "the
    segment set is closed" and every analysis total there as a lower bound. Each test starts from a registry that found none."""
    yield
    segopen = sys.modules.get("src.database.segment_open")
    if segopen is not None:
        segopen._LAST_HAD_SEGMENTS = False
        segopen._REGISTRY_UNREAD = False
        segopen._REGISTRY_EVER_READ = False  # row 721: as a process that has not read the registry yet


@pytest.fixture(autouse=True)
def _restore_claim_reset():
    """Row 619 (R907): a restore holds the process's one restore claim until its worker ends. A test that leaves a worker parked (a
    fake restore that never returns, a manager it never waits for) would refuse every later test's restore; each test starts free."""
    yield
    import sys as _sys

    claim = _sys.modules.get("src.backup.restore_claim")
    if claim is not None:
        claim._reset_for_tests()


@pytest.fixture(autouse=True)
def _upkeep_stop_reset():
    """Row 1285: a lifespan's shutdown stops the startup upkeep and the boot sequence for the rest of the process (a real process
    starts no upkeep after its shutdown). A test that runs either outside a lifespan starts with neither stopped."""
    import sys as _sys

    main_mod = _sys.modules.get("src.api.main")
    if main_mod is not None:
        main_mod._boot_open_stop.clear()
    seq = _sys.modules.get("src.api.boot_sequence")
    if seq is not None:
        seq.allow()
    yield


#: Row 592: the suite's own store and the lock-safe reader, resolved at the first test's setup (before any fixture of it runs), never
#: at import: this module must import ``src.database.session`` exactly once, on its own line (tests/test_suite_dir_guard.py).
_SUITE_DB_READ: dict = {}


def _suite_db_head_is_foreign() -> bool:
    """Row 592: True when the suite's store is gone, or is there, not empty, and its first 16 bytes are not SQLite's header."""
    if not _SUITE_DB_READ:
        session = sys.modules.get("src.database.session")
        url = getattr(session, "DATABASE_URL", "") or ""
        from src.database.connect import read_at, store_reader

        _SUITE_DB_READ.update(path=Path(url.removeprefix("sqlite:///")) if url.startswith("sqlite") else None,
                              read_at=read_at, store_reader=store_reader)
    path = _SUITE_DB_READ["path"]
    if path is None:
        return False
    if not path.exists():  # unlinked: on POSIX the pool reads on through its open descriptors, so only the name shows it
        return True
    # Through the app's lock-safe reader, never the builtin open: closing a plain descriptor on the store would drop the suite pool's
    # POSIX locks on it (R789).
    try:
        with _SUITE_DB_READ["store_reader"](path) as fd:
            head = _SUITE_DB_READ["read_at"](fd, 16, 0)
    except Exception:  # gone, held, or a module-scoped replacement still in place: not this check's to judge
        return False
    return bool(head) and head != b"SQLite format 3\x00"


class _SuiteDbGuard:
    """Row 592: a test that leaves the suite's own store with a header that is not SQLite's (an erase that named it, an encryption
    of it) fails at its teardown, by name. On Windows such a file cannot be unlinked while the suite's pool holds it, so its
    overwritten page 1 stayed and every later test read the store as encrypted (389 failures in one shard, all after the one test
    that did it). Hooks, not a fixture: the read comes after EVERY fixture of the test is finalized, so a test's monkeypatch (a
    replaced clock, a replaced module) is undone first. A plugin object because this file already defines the two hook names."""

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_setup(self, item):
        item._oo_suite_db_foreign_before = _suite_db_head_is_foreign()  # already so: an earlier test did it, and was named
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item, nextitem):
        result = yield
        if not getattr(item, "_oo_suite_db_foreign_before", True) and _suite_db_head_is_foreign():
            raise AssertionError(f"{item.nodeid} left the suite's own store ({_SUITE_DB_READ['path'].name}) gone or with a header that is "
                                 "not SQLite's: a test erases or encrypts only a store in its own temporary folder")
        return result


class _DiskWatch:
    """Row 592, CI only: name the test after which the temporary folder's drive lost 256 MiB or more. A Windows shard ran its
    runner's disk full two thirds of the way through (NTFS allocates what a POSIX file system leaves as a hole), and a run that
    dies of it prints no summary. Written to the worker's stderr, which the job log keeps; stdout is xdist's channel."""

    _STEP = 256 * 1024 * 1024

    def __init__(self) -> None:
        self._last: int | None = None

    def _free(self) -> int | None:
        try:
            return shutil.disk_usage(tempfile.gettempdir()).free
        except OSError:
            return None

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_setup(self, item):
        self._last = self._free()  # before the test's own fixtures: what it takes is measured from here
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item, nextitem):
        result = yield
        free = self._free()
        if free is not None:
            if self._last is not None and self._last - free >= self._STEP:
                line = f"[disk] {item.nodeid}: -{(self._last - free) >> 20} MiB, {free >> 20} MiB free on the temporary folder's drive\n"
                with contextlib.suppress(OSError):
                    os.write(2, line.encode("utf-8", "replace"))
            self._last = free
        return result


@pytest.fixture(autouse=True)
def _write_gate_not_leaked(request):
    """Guard against the gate-leak HANG class of bug: a test must never leave the
    single-writer gate held — the next writer would block forever (it once did,
    silently, until faulthandler pinned it). Recover the gate, then fail the
    offending test by name so a leak surfaces as a clear failure, never a hang.

    A LEGITIMATE background writer can still be mid-commit at teardown — notably the
    briefing-refresh DAEMON kicked by ``/api/briefing/refresh`` (non-blocking by design,
    #455), which writes on its own session after the request returns. That is NOT a leak,
    so when the gate is held we WAIT briefly for it to drain; a real leak (a session
    flushed but never committed/closed) never releases, so the bounded wait still surfaces
    it. The wait only runs on the rare teardown that overlaps a background write."""
    import time

    from src.database.writer import write_gate as _g

    yield
    if _g.stats()["held"]:
        deadline = time.monotonic() + 5.0
        while _g.stats()["held"] and time.monotonic() < deadline:
            time.sleep(0.02)
    if _g.stats()["held"]:
        _g._reset_for_tests()  # recover so the rest of the suite still runs
        raise AssertionError(
            f"{request.node.nodeid} left the single-writer write gate HELD "
            "(would hang the next writer): a session was flushed but never "
            "committed/rolled-back/closed. Use session_scope()/get_db, or close()."
        )


@pytest.fixture
def roomy_memory(monkeypatch):
    """Row 444: the available-memory reading an encrypted merge checks (``maintenance._available_mb_now``, read by
    ``merge.check_memory_for_encrypted_merge``), held at 16 GB. Without it a test that restores into an encrypted corpus
    passes or fails by how much memory the runner has free at that moment: at 300 MB free the merge rightly refuses with
    its named message. A file whose tests are not about that refusal opts in with
    ``pytestmark = pytest.mark.usefixtures("roomy_memory")``; the refusal itself is pinned in
    ``tests/test_merge_encrypted_temp.py``, and a test that sets its own reading still wins (its monkeypatch runs later)."""
    from src.database import maintenance

    monkeypatch.setattr(maintenance, "_available_mb_now", lambda: 16_384.0)


@pytest.fixture(autouse=True)
def _memory_guard_not_leaked():
    """The RSS memory guard (P0.3 E3) is a process-global latch; a test that
    legitimately trips it (e.g. a monitor tick fed low-memory vitals) must
    never leak a paused-low-memory state into the next test — the same
    order-dependent-pollution class as the write-gate guard above."""
    yield
    from src.scheduler.memguard import memory_guard

    memory_guard.reset(reason="test isolation")


@pytest.fixture(autouse=True)
def _storage_guard_not_leaked():
    """The storage guard (WAL pinned / drive nearly full) is a process-global latch, the
    same order-dependent-pollution class as the memory guard above: a test that engages it
    (or feeds it a full-disk error) must never leak a paused collection into the next one.
    Reset on the way in as well as out, like the caches below."""
    from src.scheduler.storage_guard import storage_guard

    storage_guard._reset_for_tests()
    yield
    storage_guard._reset_for_tests()


@pytest.fixture(autouse=True)
def _damage_registry_not_leaked():
    """The database-damage latch (database/damage.py) is a process-global, per-file pause: a test
    that damages a copy of a database must never leave the corpus (or the Wikipedia lane) paused
    for the next one, nor carry its incident record into it."""
    from src.database import damage

    damage.registry._reset_for_tests()
    # A first failed read is re-read by itself in production (``verify.reread``) and the pause ends when the read is clean. A test that
    # injects an error into a healthy file asked for the latch it injected, so the suite runs the process-global registry with the
    # re-read off (a registry a test builds for itself has it off unless it asks, and tests/test_damage_reread.py turns it on for the global one).
    damage.registry.rereads = False
    yield
    damage.registry._reset_for_tests()
    damage.registry.rereads = True


@pytest.fixture(autouse=True)
def _early_boot_wal_reading_not_leaked():
    """``main._serve()`` takes the boot -wal reading before the store is opened (``forensics.take_boot_wal_reading``) and the next
    ``record_session_start()`` consumes it: a test that runs ``_serve`` in-process with the server stubbed leaves it behind, and the next
    test that records a boot would use a reading taken for another data directory."""
    from src.monitoring import forensics

    forensics._EARLY_WAL = None
    forensics._EARLY_PAGES = None  # the page reading is taken beside it (``take_boot_wal_reading``) and consumed by the same call
    yield
    forensics._EARLY_WAL = None
    forensics._EARLY_PAGES = None


@pytest.fixture(autouse=True)
def _wiki_lane_approval_not_leaked():
    """R772(a): ``src.wiki.service`` remembers the transport the lane was last approved under (``_APPROVED``) and any hold
    (``_HELD``), process-wide. A test that starts the real lane leaves them set for the next test on the same worker, which would
    then see a hold it never caused as soon as it changed the transport. Reset after each test, only when the module is loaded
    (importing it here would load the whole lane for every test)."""
    yield
    service = sys.modules.get("src.wiki.service")
    if service is not None:
        service._APPROVED = None
        service.clear_hold()


@pytest.fixture(autouse=True)
def _pending_resume_not_leaked():
    """SCHED-1's resume watcher is a process-global daemon: any test whose resume
    runs out of retries hands off to one, and it polls every RESUME_POLL_S for the
    rest of the session -- calling start() on whatever scheduler it was handed and
    keeping ``resume_pending()`` set in every later status payload. Retire it at
    teardown, as a shutdown does; a retired watcher leaves at its next look.
    Imported BEFORE the test: a test may patch ``__import__`` to hide the runner."""
    from src.scheduler.runner import cancel_pending_resume

    yield
    cancel_pending_resume()


@pytest.fixture(autouse=True)
def _isolated_robots_cache_path(tmp_path, monkeypatch):
    """A5 (2026-07-24 throughput brief, C4): EthicalFetcher now persists an
    in-TTL robots.txt verdict to a shared data_dir() sidecar BY DEFAULT (the
    point: make_fetcher() builds a brand-new instance every pass, so this is
    what stops every pass re-fetching robots.txt for every host). Left
    pointed at the real (session-isolated but still SHARED-across-tests)
    data_dir, two unrelated tests fetching the same domain (e.g.
    "example.com") would leak a robots decision from one into the other —
    the same order-dependent-pollution class the write-gate/memory-guard
    fixtures above guard against. Point the DEFAULT path at a fresh per-test
    tmp file so a test that never asks for this feature is unaffected; a
    test that explicitly passes its own ``robots_cache_path=`` (the
    persistence tests themselves, tests/test_robots_cache_persistence.py) is
    unaffected either way."""
    import src.ingest as _ingest_mod

    monkeypatch.setattr(_ingest_mod, "_robots_cache_path", lambda: tmp_path / "robots_cache.json")


def _stop_leaked_liveness_thread(timeout: float = 5.0) -> None:
    """Stop the session ledger's liveness thread a test left running.

    ``record_boot`` starts it (a daemon thread, one per process) unless ``OO_SESSION_LIVENESS=0``, and
    only ``record_end`` stops it, so a test that boots the app and never ends the session leaves it
    ticking every few seconds for the rest of the run. Its loop calls the vitals history's ``tick()``
    on the REAL clock, which a LATER test that started the recorder (``hist``) then finds in its rows: a
    sample stamped at the run's own wall time ahead of the injected ones, and the injected ones read as a
    step back of years (seen once on a CI run: ``test_one_wrong_typed_field_costs_that_field...[minutes-None]``).
    Stopped here WITHOUT ``stop_liveness()``, which also flushes the history into whatever data dir is
    current at teardown. Looked up in ``sys.modules`` so a test that never imported it pays nothing."""
    import sys

    sh = sys.modules.get("src.monitoring.session_history")
    thread = getattr(sh, "_THREAD", None)
    if sh is None or thread is None or not thread.is_alive():
        return
    sh._STOP.set()  # ``start_liveness`` clears it again
    thread.join(timeout=timeout)
    if not thread.is_alive():  # one that outlived the wait is still the process's thread: say so, never a second one
        sh._THREAD = None


#: WHAT THIS BOUND PROTECTS: the wait for a briefing rebuild a test started (a GET of /api/briefing on a stale cache, a scheduler pass) to
#: finish before the next test begins. A rebuild is a run of whole-corpus scans on a test database (its time is not measured); the bound is
#: generous and exists so a thread that never ends fails the test that left it, by name, instead of silently running into the next ones (R332: a
#: leaked ``oo-briefing-refresh`` was alive in later tests and resolved its cache folder lazily, from whatever ``OO_DATA_DIR`` they had set).
_BRIEFING_THREAD_JOIN_S = 30.0
_BRIEFING_THREAD_NAMES = ("oo-briefing-refresh", "oo-briefing-bg")
#: Threads already reported as survivors, so a thread that outlives the bound fails the ONE test that left it and is not waited on (up to the
#: bound again) and blamed on every test after it. Weak: a thread that ends is forgotten.
_BRIEFING_THREADS_REPORTED: weakref.WeakSet[threading.Thread] = weakref.WeakSet()


def _quiesce_briefing_threads(nodeid: str, timeout: float = _BRIEFING_THREAD_JOIN_S) -> None:
    """Join the briefing rebuild threads a test left running, for at most ``timeout`` seconds in all; raise, naming the thread and the test,
    for one that is still alive after that. A thread reported once is not waited on or reported again.

    Stated limits: this runs at the LAST teardown (autouse fixtures are torn down in reverse order of setup and this one is set up first), so
    a thread still running then sees the suite's own folder and the real functions, not the test's patches; and it covers the thread the
    briefing service starts and the scheduler's ``oo-briefing-bg`` by NAME only."""
    live = [
        t
        for t in threading.enumerate()
        if t.name in _BRIEFING_THREAD_NAMES and t is not threading.current_thread() and t not in _BRIEFING_THREADS_REPORTED
    ]
    end = time.monotonic() + timeout
    joined: list[threading.Thread] = []
    for t in live:
        while True:
            try:
                t.join(timeout=max(0.0, end - time.monotonic()))
                joined.append(t)
                break
            except RuntimeError:  # listed by ``enumerate`` but not yet running its first instruction: it cannot be joined until it has started
                if time.monotonic() >= end:
                    break
                time.sleep(0.005)
    left = [t for t in live if t not in joined or t.is_alive()]
    if left:
        _BRIEFING_THREADS_REPORTED.update(left)
        raise AssertionError(
            f"{nodeid}: {', '.join(sorted(t.name for t in left))} still running {timeout:g} s after the test ended; a briefing rebuild must not outlive the test that started it"
        )


@pytest.fixture(autouse=True)
def _briefing_threads_quiesced(request):
    """No briefing rebuild thread runs into the next test (see ``_quiesce_briefing_threads``)."""
    yield
    _quiesce_briefing_threads(request.node.nodeid)


#: A retired resume watcher (``oo-resume-watch``) leaves the moment ``cancel_pending_resume`` sets its wake Event, so a short join is enough; one
#: still alive after it is a real leak.
_RESUME_WATCHER_JOIN_S = 2.0
#: The real ``threading.enumerate`` and ``time.monotonic``, taken at import. Every test's ``monkeypatch`` is set up before this fixture (the autouse
#: ``_isolated_robots_cache_path`` asks for it) and so is undone AFTER this fixture's teardown: a test that patched ``threading.enumerate`` with nameless
#: fakes (``test_thread_census``) or ``time.monotonic`` with a short script of ticks (``test_diagnostics_runs``, ``test_session_history``) is still patched here.
_enumerate_threads = threading.enumerate
_monotonic = time.monotonic


@pytest.fixture(autouse=True)
def _resume_watchers_retired(request):
    """No ``oo-resume-watch`` thread outlives the test that started it. A watcher a test left behind (a backup/restore path whose resume retries ran
    out) was still alive in a LATER test of another file, in whatever order the shard dealt them: ``test_resume_watcher_thread_start_failure``
    failed on CI shard 2 with 'a watcher is alive' although it starts none. Retire the claim (``cancel_pending_resume`` bumps the generation and wakes
    the watcher), join briefly, and fail the test that left one still running, by name. Looked up in ``sys.modules`` so a test that never imported the
    scheduler pays nothing."""
    yield
    import sys

    runner = sys.modules.get("src.scheduler.runner")
    if runner is None:
        return
    runner.cancel_pending_resume()
    me = threading.current_thread()
    live = [t for t in _enumerate_threads() if t.name == "oo-resume-watch" and t is not me]
    end = _monotonic() + _RESUME_WATCHER_JOIN_S
    for t in live:
        with contextlib.suppress(RuntimeError):  # listed but not yet started
            t.join(timeout=max(0.0, end - _monotonic()))
    left = [f"{t.name} (ident {t.ident})" for t in live if t.is_alive()]
    assert not left, f"{request.node.nodeid} left a resume watcher running: {left}"


#: The boot janitor's sweep of remembered backup drives (``oo-backup-remembered-sweep``) reads the data folder's
#: ``backup-temp-dests.json`` and walks local folders: on a test machine it ends in well under a second.
_REMEMBERED_SWEEP_JOIN_S = 10.0


@pytest.fixture(autouse=True)
def _remembered_sweep_joined(request):
    """No ``oo-backup-remembered-sweep`` thread outlives the test that started it. An app boot (``cleanup_stale_staging``)
    starts it on a daemon thread, and one a test left running finished in a LATER test, where it rewrote that test's own
    ``backup-temp-dests.json`` (row 166 g: a GET looked as if it had written the file). Join it, briefly, and fail the
    test that left one still running, by name. Looked up in ``sys.modules`` so a test that never imported it pays nothing."""
    yield
    import sys

    sb = sys.modules.get("src.backup.stream_backup")
    if sb is None:
        return
    me = threading.current_thread()
    live = [t for t in _enumerate_threads() if t.name == "oo-backup-remembered-sweep" and t is not me]
    end = _monotonic() + _REMEMBERED_SWEEP_JOIN_S
    for t in live:
        with contextlib.suppress(RuntimeError):  # listed but not yet started
            t.join(timeout=max(0.0, end - _monotonic()))
    left = [f"{t.name} (ident {t.ident})" for t in live if t.is_alive()]
    assert not left, f"{request.node.nodeid} left the remembered-drive sweep running: {left}"


#: Row 775: how long a registered background job a test started may take to end after the test (a fake worker ends in milliseconds; a
#: real one on a test database in well under this), then how long a cancelled one gets to reach its next safe point.
_JOB_JOIN_S = 10.0
_JOB_CANCEL_JOIN_S = 5.0
#: Job threads already reported, so one that outlives every wait fails the ONE test that started it, not every test after it.
_JOB_THREADS_REPORTED: weakref.WeakSet[threading.Thread] = weakref.WeakSet()


#: The real ``threading.Thread`` methods, taken at import: the guard joins and asks with these, never through anything a test patched.
_Thread = threading.Thread
_thread_join = threading.Thread.join
_thread_is_alive = threading.Thread.is_alive


def _job_threads() -> dict[threading.Thread, object]:
    """``{thread: job}`` for every registered job whose worker is a REAL, live ``threading.Thread``. Read from the registry's own table
    with ``getattr``, never through the jobs module's helpers (a test may have patched ``running_job_threads`` and its siblings), and
    never raises: a fake a test put in the table (an object with only ``is_alive``, a job without a thread) is not a job here."""
    bg = sys.modules.get("src.jobs.background")
    if bg is None:
        return {}
    try:
        jobs = list(getattr(bg, "_REGISTRY", {}).values())
    except Exception:  # noqa: BLE001 - a table a test replaced with something else: nothing to judge
        return {}
    out: dict[threading.Thread, object] = {}
    for job in jobs:
        t = getattr(job, "_thread", None)
        try:
            if isinstance(t, _Thread) and _thread_is_alive(t):
                out[t] = job
        except Exception:  # noqa: BLE001 - not a thread we can read: not judged
            continue
    return out


def _running_job_threads() -> dict[threading.Thread, str]:
    """``{thread: kind}`` of :func:`_job_threads`."""
    return {t: str(getattr(job, "kind", "?")) for t, job in _job_threads().items()}


def _ask_to_stop(job: object) -> None:
    """The job's own cooperative stop, read off the object (the Event its worker polls), only when it says it can be cancelled."""
    stop = getattr(job, "_stop", None)
    if getattr(job, "cancellable", False) is True and isinstance(stop, threading.Event):
        stop.set()


def _jobs_left_by(nodeid: str, before: set, join_s: float = _JOB_JOIN_S, cancel_join_s: float = _JOB_CANCEL_JOIN_S) -> None:
    """Wait for the jobs whose REAL worker thread started since ``before`` (the threads alive then); ask the ones still running to
    stop (when they can be), wait again, and raise naming them and the test. Only that failure is raised; a thread reported once is
    not waited on or reported again."""
    started = {t: job for t, job in _job_threads().items() if t not in before and t not in _JOB_THREADS_REPORTED}
    if not started:
        return
    left: dict[threading.Thread, str] = {}
    try:
        end = _monotonic() + join_s
        for t in started:
            with contextlib.suppress(RuntimeError):  # listed but not yet started
                _thread_join(t, max(0.0, end - _monotonic()))
        waiting = {t: job for t, job in started.items() if _thread_is_alive(t)}
        if not waiting:
            return
        for job in waiting.values():
            with contextlib.suppress(Exception):
                _ask_to_stop(job)
        end = _monotonic() + cancel_join_s
        for t in waiting:
            with contextlib.suppress(RuntimeError):
                _thread_join(t, max(0.0, end - _monotonic()))
        left = {t: str(getattr(job, "kind", "?")) for t, job in waiting.items()}
        _JOB_THREADS_REPORTED.update(t for t in left if _thread_is_alive(t))
    except Exception:  # noqa: BLE001 - the guard judges; it never fails a test for its own trouble
        return
    raise AssertionError(
        f"{nodeid} left background jobs running {join_s:g} s after it ended: {', '.join(sorted(left.values()))} "
        "(asked to stop where it can be); a test that starts a job waits for it or stops it"
    )


@pytest.fixture(autouse=True)
def _no_background_job_outlives_its_test(request):
    """Row 775: no registered background job (``src.jobs.background``) a test started runs into the next test. Seen on main's run of
    the #2586 merge: a first-run preflight job (``first-run-preflight``, a writer) started by an earlier test of the worker was still
    running when tests/test_import_prestage.py ran, and its imports were refused with "a background job is writing to your corpus".
    A job started during the test is waited for; one still running then is asked to stop (when it can be), waited for again, and the
    test that left it fails, by job kind (``_jobs_left_by``). Jobs already running when the test began are not this test's. Looked
    up in ``sys.modules`` so a test that never imported the registry pays nothing."""
    before = set(_running_job_threads())
    yield
    _jobs_left_by(request.node.nodeid, before)


@pytest.fixture(autouse=True)
def _empty_curated_domains_not_cached():
    """An EMPTY read of the curated catalogue domains never outlives the test it happened in. The set is cached once per
    process (``src.catalog.provenance_scope._curated_catalogue_domains``, ``lru_cache``); a worker that read configs/
    while it was missing (row 180: tests/test_config.py renamed it away and back) kept ``frozenset()`` for every later
    test, and three ``test_curated_catalog_stamp`` tests failed on #2140. A non-empty set is the shipped answer and
    stays cached (re-parsing the catalogues per test would cost seconds); an empty one is dropped, so the next reader
    looks again. Looked up in ``sys.modules`` so a test that never imported it pays nothing."""
    yield
    import sys

    mod = sys.modules.get("src.catalog.provenance_scope")
    fn = getattr(mod, "_curated_catalogue_domains", None)
    if fn is None or not hasattr(fn, "cache_info") or fn.cache_info().currsize == 0:
        return
    if not fn():  # a hit: the cached value, no parse
        fn.cache_clear()


@pytest.fixture(autouse=True)
def _vitals_history_isolated():
    """The vitals history (``src.monitoring.vitals_history``, R119) is a process-global recorder
    the session ledger's liveness thread starts at boot: it keeps its rows in memory, writes a
    file in whatever ``data_dir()`` is current and puts a counting handler on the ROOT logger --
    the same order-dependent-pollution class as the guards above. Reset it on the way out so a
    test that boots the app does not leave a handler counting every later test's log lines, and
    stop the thread that feeds it (``_stop_leaked_liveness_thread``) so it cannot tick a later
    test's recorder with the real clock.
    Looked up in ``sys.modules`` so a test that never imported it pays nothing."""
    yield
    import sys

    _stop_leaked_liveness_thread()  # first: a tick in flight must finish before the reset below
    mod = sys.modules.get("src.monitoring.vitals_history")
    if mod is not None:
        mod.reset_for_tests()
    runs = sys.modules.get("src.monitoring.diagnostics_runs")
    if runs is not None:
        runs.reset_for_tests()  # a transfer a test started and never finished is not "sending now" in the next


@pytest.fixture(autouse=True)
def _storage_events_isolated():
    """The storage-events journal (``src.monitoring.storage_events``) is process-global: its sites (the write gate, the storage guard,
    every checkpoint, the unlock) record into memory and a background thread writes ``storage_events.json`` in whatever ``data_dir()``
    is current, so one test's holds and checkpoints would be read back as an earlier process's by the next. Reset it, and remove its
    file, on the way out. Looked up in ``sys.modules`` so a test that never imported it pays nothing."""
    yield
    import sys

    mod = sys.modules.get("src.monitoring.storage_events")
    if mod is not None:
        mod.reset_for_tests()


@pytest.fixture(autouse=True)
def _dedup_front_isolated():
    """C12 (2026-07-24 throughput brief, A2): the in-memory dedup front
    (``src.ingest.dedup_front``) is a process-global cache by design (dedup
    warmth must persist across sessions/fetchers within one running app) --
    the same order-dependent-pollution class as the write-gate/memory-guard
    fixtures above. Left shared, one test storing "https://example.com/1"
    could make a LATER, unrelated test's dedup check for the same URL/hash a
    false-front-hit even though that test's own isolated DB has no such row."""
    from src.ingest import dedup_front

    dedup_front._reset_for_tests()
    yield
    dedup_front._reset_for_tests()


@pytest.fixture(autouse=True)
def _source_country_rollup_isolated():
    """W2 (2026-07-26 hardware diagnostics): the ``/api/database/countries``
    in-memory rollup (``src.analytics.source_country_rollup``) is a
    process-global, bind-aware singleton by design -- the SAME order-dependent-
    pollution class as the fixtures above. Left shared, any test that calls
    ``refresh()`` against the real app engine (e.g. an off-peak-maintenance
    wiring test) leaves a WARM rollup a LATER, unrelated test sees via the same
    bind -- serving stale data instead of the fresh live compute that test
    expects (caught live: test_database_api.py's countries-breakdown test failed
    only when preceded by test_offpeak_maintenance.py, never alone)."""
    from src.analytics import source_country_rollup

    source_country_rollup._reset_for_tests()
    yield
    source_country_rollup._reset_for_tests()


@pytest.fixture(autouse=True)
def _source_type_rollup_isolated():
    """D3 (2026-09-11): the ``/api/insights/source-types`` in-memory rollup
    (``src.analytics.source_type_rollup``) is a process-global, bind-aware
    singleton by design -- the SAME order-dependent-pollution class as
    ``_source_country_rollup_isolated`` just above (and the exact incident that
    fixture's own docstring records, for the sibling rollup this one mirrors).
    Left shared, a test that calls ``refresh()`` against the real app engine
    would leave a WARM rollup a LATER, unrelated test sees via the same bind."""
    from src.analytics import source_type_rollup

    source_type_rollup._reset_for_tests()
    yield
    source_type_rollup._reset_for_tests()


@pytest.fixture(autouse=True)
def _served_counts_cache_isolated():
    """S3.2 (2026-09-02): the polled-count cache (``src.api.served_cache``) is a
    process-global, bind-aware singleton by design -- the SAME order-dependent-
    pollution class as the fixtures above, and the one it is most likely to hit,
    because ``/api/database/stats`` is reached by settings, backup, library and
    home tests alike. Left shared, the FIRST test to warm it leaves counts every
    later test on the same bind is served instead of the live numbers it just
    wrote. Cleared on the way IN as well as out: a test that fails mid-way must
    not hand its warm entry to the next one."""
    from src.api import served_cache

    served_cache.invalidate()
    yield
    served_cache.invalidate()


@pytest.fixture(autouse=True)
def _pool_watch_isolated():
    """S2.6 (2026-09-02): the pooled-connection checkout register
    (``src.database.pool_watch``) is a process-global by design -- it must span
    sessions to name a WAL pinner. The listeners are attached to the real app
    engine, so a test that leaves a connection checked out (or one whose engine
    is disposed without a checkin) would leave a row a LATER test's assertion
    reads as its own -- the same order-dependent-pollution class as the fixtures
    above. Clearing the RECORD, never the listeners: detaching them would make
    every later test measure an instrument that is not running."""
    from src.database import pool_watch

    pool_watch._reset_for_tests()
    yield
    pool_watch._reset_for_tests()


@pytest.fixture(autouse=True)
def _no_settings_write_is_entered_holding_the_single_writer_gate():
    """``OO_KV_STRICT_GATE_ORDER=1`` (set at the top of this file) makes ``kv_store`` record every settings write entered by a thread that
    holds the gate. It also raises, but thirteen callers wrap a save in ``except Exception``, which swallows the raise: the list is what
    cannot be swallowed. A test that PROVOKES the violation on purpose empties the list itself."""
    from src.config import kv_store

    kv_store.STRICT_VIOLATIONS.clear()
    yield
    seen = list(kv_store.STRICT_VIOLATIONS)
    kv_store.STRICT_VIOLATIONS.clear()
    assert not seen, (
        f"a settings write was entered holding the single-writer gate {len(seen)} time(s) (see kv_store.kv_set_json); the list is "
        "process-global, so fix the CALLER each entry names, which may belong to a thread another test left running:\n  " + "\n  ".join(seen)
    )


_AIRPLANE_ORIGINALS = (
    "_orig_getaddrinfo",
    "_orig_create_connection",
    "_orig_connect",
    "_orig_connect_ex",
    "_orig_tunnel",
    "_orig_putrequest",
    "_orig_gethostbyname",
    "_orig_gethostbyname_ex",
    "_orig_gethostbyaddr",
    "_orig_getnameinfo",
    "_orig_bind",
    "_orig_sendto",
    "_orig_sendmsg",
    "_orig_proactor_connect",
    "_orig_proactor_sendto",
)


def _process_wide_network_calls() -> dict[str, object]:
    """The process-wide network entry points a test may swap and must put back. The class attributes are read with ``getattr`` on the
    class, which resolves through the MRO to the very same descriptor whether it is inherited or was set back on the subclass. The
    airplane module's saved originals are listed too: an uninstall COPIES them onto the calls above, so a
    stand-in left on one of them turns up on ``socket`` in whichever test uninstalls next, and that test would be the one blamed."""
    import http.client
    import socket

    calls: dict[str, object] = {
        "socket.getaddrinfo": socket.getaddrinfo,
        "socket.create_connection": socket.create_connection,
        "socket.socket.connect": socket.socket.connect,
        "socket.socket.connect_ex": socket.socket.connect_ex,
        "http.client.HTTPConnection._tunnel": http.client.HTTPConnection._tunnel,  # type: ignore[attr-defined]
        "http.client.HTTPConnection.putrequest": http.client.HTTPConnection.putrequest,
        "socket.gethostbyname": socket.gethostbyname,
        "socket.gethostbyname_ex": socket.gethostbyname_ex,
        "socket.gethostbyaddr": socket.gethostbyaddr,
        "socket.getnameinfo": socket.getnameinfo,
        "socket.socket.bind": socket.socket.bind,
        "socket.socket.sendto": socket.socket.sendto,
        "socket.socket.sendmsg": getattr(socket.socket, "sendmsg", None),
    }
    # Imported here, at the first test's setup and so before any test has swapped a call: the module captures the stdlib's functions at
    # import, and the first fetch of a process used to be the one to import it, inside a test's ``monkeypatch`` window, which made the
    # test's stand-in the "real" call for the rest of the process. Importing it installs nothing.
    import src.ingest.airplane as airplane

    for attr in _AIRPLANE_ORIGINALS:
        calls["airplane." + attr] = getattr(airplane, attr)
    # R643: Windows only, where the stdlib proactor's two entry points are patch points too.
    proactor = getattr(sys.modules.get("asyncio.windows_events"), "IocpProactor", None)
    if proactor is not None:
        calls["asyncio.windows_events.IocpProactor.connect"] = proactor.connect
        calls["asyncio.windows_events.IocpProactor.sendto"] = proactor.sendto
    return calls


def _put_network_call_back(name: str, value: object) -> None:
    import http.client
    import socket
    import sys

    if name.startswith("airplane."):
        setattr(sys.modules["src.ingest.airplane"], name.removeprefix("airplane."), value)
        return
    # Every other name is "<owner>.<attribute>" from _process_wide_network_calls. An unknown owner is a KeyError, never a write to some
    # other call (it used to fall through to HTTPConnection._tunnel, which a later test then found replaced by gethostbyname).
    owners: dict[str, object] = {
        "socket": socket,
        "socket.socket": socket.socket,
        "http.client.HTTPConnection": http.client.HTTPConnection,
    }
    proactor = getattr(sys.modules.get("asyncio.windows_events"), "IocpProactor", None)
    if proactor is not None:
        owners["asyncio.windows_events.IocpProactor"] = proactor
    owner, attr = name.rsplit(".", 1)
    if value is None:  # an optional call this platform lacks (socket.socket.sendmsg on Windows): take off what a test added
        if attr in vars(owners[owner]):
            delattr(owners[owner], attr)
        return
    setattr(owners[owner], attr, value)


def _owner_name(owner: object) -> str:
    """``socket`` for the module, ``socket.socket`` and ``http.client.HTTPConnection`` for the classes: the name a reader would write."""
    if isinstance(owner, type):
        return f"{owner.__module__}.{owner.__qualname__}"
    return str(getattr(owner, "__name__", owner))


def _airplane_guard_removed_while_flagged_installed() -> list[str]:
    """The patched calls that hold the REAL function although ``airplane._installed`` says the guard is in: the guard was removed by a write
    (a ``monkeypatch`` undo that recorded the real call before the install did) that never told the flag."""
    import src.ingest.airplane as airplane

    return [f"{_owner_name(owner)}.{attr}" for owner, attr, _wrapper in airplane.removed_while_installed()]


def _defined_in_a_test(fn: object) -> bool:
    """True for a plain function (a lambda or inner function) or a bound method written in test code. A ``MagicMock`` or a
    ``functools.partial`` reports its library as ``__module__`` and is not seen; every stand-in this suite has used is a lambda."""
    module = getattr(fn, "__module__", None) or ""
    return module == "conftest" or module.split(".")[0] == "tests"


#: The cached functions that resolve a DATABASE DRIVER'S exception classes (``sqlcipher3`` beside SQLAlchemy and stdlib ``sqlite3``), as
#: "module:function". Row 188: a test that put a fake ``sqlcipher3`` in ``sys.modules`` (to stand in for the encrypted driver's own
#: IntegrityError) made ``src.database.write.is_locked_error`` resolve its classes while the fake was in, and the ``lru_cache`` kept that answer
#: for the rest of the worker, so a REAL sqlcipher3 "database is locked" read as not locked in a later test, far from the cause, depending on
#: which file the worker ran first. tests/test_driver_class_caches.py pins that every such cached function in ``src`` is listed here.
DRIVER_CLASS_CACHES = (
    "src.database.write:_db_operational_error_types",
    "src.database.write:_db_integrity_error_types",
    "src.backup.merge:_db_integrity_error_types",
)


def _driver_class_leaks() -> list[str]:
    """What a test left of a fake database driver, each put right as it is found: a ``sqlcipher3`` entry in ``sys.modules`` that is not a
    module, and a cached driver-class answer that differs from the one computed now (resolved while a fake was in, or while the real one was
    hidden). Only a cache a test has filled is compared, and only modules already imported, so the check imports nothing."""
    import types as _types

    leaks: list[str] = []
    for name in ("sqlcipher3", "sqlcipher3.dbapi2"):
        mod = sys.modules.get(name)
        if mod is not None and not isinstance(mod, _types.ModuleType):
            sys.modules.pop(name, None)
            leaks.append(f"sys.modules[{name!r}] is a {type(mod).__name__}, not the driver")
    for spec in DRIVER_CLASS_CACHES:
        mod_name, fn_name = spec.split(":")
        fn = getattr(sys.modules.get(mod_name), fn_name, None)
        if fn is None or not fn.cache_info().currsize:
            continue
        cached = fn()
        fresh = fn.__wrapped__()
        if cached != fresh:
            fn.cache_clear()
            leaks.append(f"{spec} cached {[c.__module__ + '.' + c.__qualname__ for c in cached]}, not {[c.__module__ + '.' + c.__qualname__ for c in fresh]}")
    return leaks


def clear_driver_class_caches() -> None:
    """Clear every cache in ``DRIVER_CLASS_CACHES`` (importing its module): what a test that fakes ``sqlcipher3`` does before and after."""
    import importlib

    for spec in DRIVER_CLASS_CACHES:
        mod_name, fn_name = spec.split(":")
        getattr(importlib.import_module(mod_name), fn_name).cache_clear()


@pytest.fixture
def driver_class_caches_cleared():
    """For a test that puts a fake ``sqlcipher3`` in ``sys.modules``: the driver-class caches are empty when it starts and when it ends, so
    nothing it resolves under the fake outlives it (row 188)."""
    clear_driver_class_caches()
    yield
    clear_driver_class_caches()


_NETWORK_CALLS_BEFORE: dict[str, dict[str, object]] = {}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    """Record the process-wide network calls BEFORE any fixture of the test is set up (see ``pytest_runtest_teardown``)."""
    _NETWORK_CALLS_BEFORE[item.nodeid] = _process_wide_network_calls()
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """A test that leaves a STAND-IN it wrote on ``socket.getaddrinfo`` (or its siblings) breaks every LATER test in the same worker,
    far from the cause: the two real-server event-loop tests failed for hours because ``test_entity_spine`` left a resolver answering
    an empty list. Checked AFTER every fixture of the test has been torn down (a ``monkeypatch`` undo included), by a hook rather than
    a fixture for that reason, and also when a fixture's teardown raised (the put-back must not depend on the teardown being clean).
    Whatever a test's own code leaves there is put back, and the test fails, by name. Only a callable DEFINED IN TEST CODE counts: the
    production airplane guard installs and uninstalls its own wrappers on purpose, once per process, and a comparison with the state
    before the test would blame every test that boots the app. A class-, module- or session-scoped fixture that installs one is not
    supported: it is set up in the first test of its scope, so the first test is blamed and the stand-in is taken out under the rest."""
    teardown_raised = False
    try:
        return (yield)
    except BaseException:
        teardown_raised = True
        raise
    finally:
        before = _NETWORK_CALLS_BEFORE.pop(item.nodeid, None)
        if before is not None:
            after = _process_wide_network_calls()
            leaked = sorted(name for name in before if name in after and after[name] is not before[name] and _defined_in_a_test(after[name]))
            for name in leaked:
                _put_network_call_back(name, before[name])
            removed = _airplane_guard_removed_while_flagged_installed()
            if removed:
                import src.ingest.airplane as airplane

                airplane._install_patches()  # patch them again, so one such test is one failure
                leaked += ["guard removed but flagged installed: " + ", ".join(removed)]
            drivers = _driver_class_leaks()
            if drivers and not teardown_raised:
                pytest.fail(
                    "this test left a fake database driver behind (" + "; ".join(drivers) + "); it was cleared, but a test that puts a fake "
                    "sqlcipher3 in sys.modules must clear the driver-class caches (tests/conftest.py DRIVER_CLASS_CACHES) before and after, "
                    "or a later test in the worker reads a real driver error with the fake's classes (row 188)",
                    pytrace=False,
                )
            if leaked and not teardown_raised:  # a teardown that already raised is the failure being reported; the put-back above still ran
                pytest.fail(
                    "this test left the process-wide network calls wrong (" + "; ".join(leaked) + "); they were put back, but a test that swaps "
                    "one must restore it itself, in the order that lets any uninstall copy the real one, and one that records a real call "
                    "before the guard is installed must install the guard first "
                    "(see tests/test_entity_spine.py::test_airplane_mode_refuses_by_name_with_the_socket_guard_armed_and_ZERO_resolutions)",
                    pytrace=False,
                )


# Row 1102: ``OO_TEST_REPEAT=N`` (a dispatch's macos_repeat, for the named macOS files) runs every collected test N times, each a
# test of its own (``[...-r0]`` to ``[...-rN-1]``), so a rare failure can be looked for in one job. Unset or 1 (every ordinary run):
# nothing is added and no test id changes. Read once and taken out of the environment, like the report variables below, so a test
# that starts pytest in a child process never passes it on; an xdist worker gets it through its ``workerinput``.
_REPEAT_RAW = os.environ.pop("OO_TEST_REPEAT", "")
_REPEAT_WORKERINPUT_KEY = "oo_test_repeat"


def _test_repeat(raw: str) -> int:
    try:
        n = int(raw) if raw else 1
    except ValueError:
        raise pytest.UsageError(f"OO_TEST_REPEAT must be a whole number, got {raw!r}") from None
    if not 1 <= n <= 500:
        raise pytest.UsageError(f"OO_TEST_REPEAT must be between 1 and 500, got {n}")
    return n


def _repeat_for(config) -> int:
    workerinput = getattr(config, "workerinput", None)
    return _test_repeat(workerinput.get(_REPEAT_WORKERINPUT_KEY, "") if workerinput is not None else _REPEAT_RAW)


def pytest_generate_tests(metafunc):
    n = _repeat_for(metafunc.config)
    if n > 1:
        metafunc.fixturenames.append("_oo_repeat")
        metafunc.parametrize("_oo_repeat", range(n), ids=[f"r{i}" for i in range(n)])


# `--dist loadfile` runs here with a FIXED placement of test files on workers instead of xdist's own first-free-worker one (CI's `test`,
# `core-only` and docs-only jobs run `-n auto --dist loadfile`). xdist's order moves with the runner's timing, and this suite has tests that
# read what an earlier test in the same process left behind: two full runs at one commit (2026-11-08) went red on two different sets of
# tests. tests/_xdist_placement.py says how a file is placed; tests/test_xdist_file_placement.py pins it. `optionalhook`: the hook exists
# only when pytest-xdist is installed, and a run without it must not fail on an unknown hook.
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getvalue("dist") != "loadfile":
        return None
    from tests._xdist_placement import FilePlacementScheduling

    config.get_terminal_writer().line(
        "xdist: --dist loadfile runs with the suite's fixed file placement (tests/_xdist_placement.py), not xdist's first-free-worker order"
    )
    return FilePlacementScheduling(config, log)


@pytest.fixture(autouse=True)
def _database_open_to_jobs():
    """R689: a client's shutdown closes the database to background jobs until the next start, and a test that starts a job with no
    client of its own must not inherit an earlier test's shutdown."""
    from src.database import after_shutdown
    from src.ingest import download_retry

    after_shutdown.clear()
    download_retry.allow_retry_timers()  # row 840: a noted shutdown must not leave a later test with no retry timers
    yield


@pytest.fixture(autouse=True)
def _panic_hold_given_back():
    """A panic wipe holds collection for good (R689 follow-up (1): the corpus is gone, nothing may start collection on that process
    again). A test that runs a real wipe must not hand that hold to the tests after it, so exactly the holds the wipe took are given
    back, and no others: any other unbalanced hold (an R383-class leak) stays visible to the tests after it."""
    from src.safety import panic

    before = panic._HOLDS_TAKEN
    yield
    taken = panic._HOLDS_TAKEN - before
    if taken <= 0:
        return
    from src.scheduler import runner

    sch = runner._scheduler
    if sch is not None and hasattr(sch, "_exclusive_holds"):
        with sch._state_lock:
            sch._exclusive_holds = max(0, sch._exclusive_holds - taken)
            if sch._exclusive_holds == 0:
                sch._start_deferred = False


@pytest.fixture(autouse=True)
def _no_wipe_left_unfinished():
    """Row 1358: a panic wipe says in the data folder that it began, and its erase takes that away last. A test that puts a stand-in in the erase's place leaves it in the
    folder this process shares, and every later test of the app would be asked about an unfinished wipe instead of answered."""
    yield
    from src.paths import data_dir_path
    from src.safety import wipe_marker

    with contextlib.suppress(OSError, RuntimeError):  # a test can leave an oo.env the app refuses to read a folder from
        wipe_marker.remove(data_dir_path())
    wipe_marker._ASKED = None
    wipe_marker._HERE.clear()
    wipe_marker._OVERWRITES, wipe_marker._SAID = 0, {}
    wipe_marker._DEVICE = None
    wipe_marker._MADE = wipe_marker._OWN_MOUNT = wipe_marker._SEEN_RUNNING = wipe_marker._ENDED_HERE = False


@pytest.fixture(autouse=True)
def _panic_rescrub_drained():
    """A real panic wipe keeps descriptors on the files it unlinked and arms a 15 s late rewrite (``oo-panic-rescrub``).
    Neither may reach the tests after it: the timer is cancelled and the descriptors let go."""
    yield
    import threading

    for t in threading.enumerate():
        if isinstance(t, threading.Timer) and t.name == "oo-panic-rescrub":  # a test may hand back stand-ins without a name
            t.cancel()
    from src.safety import crypto_erase

    if crypto_erase.held_count():
        crypto_erase.rescrub_held(close=True)
    for generation in list(crypto_erase._LINKED_HELD):  # row 1613: those behind a ``corpus`` link are kept apart
        crypto_erase.rescrub_linked(generation, close=True)


@pytest.fixture
def no_cgroup_limit(monkeypatch):
    """The process runs under no cgroup memory limit, whatever the machine running the suite says.

    A test that fakes the machine's memory (``total_ram_mb``, ``_mem_reading``) means "a machine of this size"; since R302 every
    memory verdict also reads the cgroup limit, and a CI runner or sandbox with a real limit would bound the faked figure."""
    from src.config import cgroup_memory

    monkeypatch.setattr(
        cgroup_memory,
        "cgroup_available_mb",
        lambda *a, **k: {"available_mb": None, "limit_mb": None, "min_limit_mb": None, "source": None, "unreadable": False},
    )


# A TEST THAT HANGS NAMES ITSELF, AND A SLOW ONE IS LISTED (row 93). The portability legs ran one test that never returned on Windows: the
# log stopped on a row of dots at 23% and the job was cancelled at its 60-minute cap 30 minutes later, with nothing saying which test it
# was. With ``OO_TEST_HANG_LIMIT_S`` set (the portability job sets it), every test is given that many seconds for setup, call and
# teardown together; past it, faulthandler's own watchdog thread (C code, so it fires even when the hung code holds the GIL) writes
# every thread's traceback, under a "Timeout" line, to ``OO_TEST_HANG_REPORT`` after the line naming the test, and ends the process.
# The file is emptied after every test that returns, so after a run it holds nothing (a clean end), the name alone (the run was
# stopped from OUTSIDE while that test ran, by the job's cap or a cancel), or the name and the tracebacks (that test hung). The CI step
# after the tests prints which. ``OO_TEST_SLOW_S`` lists every test that took longer than that, as it ends, in ``OO_TEST_SLOW_REPORT``:
# written line by line, so a leg cancelled at its cap still says where its time went (a ``--durations`` table prints only at the end).
# Unset, nothing is armed and nothing is written. The variables are taken OUT of the environment once read: a test that runs pytest in a
# child process from the same folder would otherwise open the same files and empty the parent's record.
# UNDER ``-n`` THE WORKERS ARE ARMED, NOT THE CONTROLLER (row 163). The portability legs ran in one process and Windows needed 86 minutes
# for a shard Linux covers in 28, so they now run ``-n 4 --dist loadfile`` like the Linux jobs. Taking the variables out of the
# environment meant a worker never saw them, so they now travel the way xdist hands a worker its settings: ``pytest_configure_node`` puts
# them in each worker's ``workerinput``, and ``pytest_configure`` arms the worker from there. Each worker writes its own files, the name
# plus ``.gw0``, ``.gw1`` ... (a worker xdist starts in place of a crashed one gets a new name, so a hang's traceback is never
# overwritten), and the controller, which runs no test, writes none. A run without xdist, or with ``-n 0``, arms its one process.
# A FAILURE IS WRITTEN DOWN AS IT HAPPENS (row 109). ``-rsfE`` prints its failure list only once the run ends, and a Windows leg the
# 90-minute cap stops never gets there: run 43960518216 showed some 170 F marks across shards 2 and 3 and not one reason. With
# ``OO_TEST_FAIL_REPORT`` set, every failed phase is appended, as it ends, to that file: the test, the phase, the crash location and the
# first lines of its message (never the locals, never a whole traceback: a report is read by people, and a message can be long).
_REPORT_VARIABLES = ("OO_TEST_HANG_LIMIT_S", "OO_TEST_HANG_REPORT", "OO_TEST_SLOW_S", "OO_TEST_SLOW_REPORT", "OO_TEST_FAIL_REPORT")
_REPORT_SETTINGS = {name: os.environ.pop(name, "") for name in _REPORT_VARIABLES}
_REPORT_WORKERINPUT_KEY = "oo_test_reports"
_HANG_LIMIT_S = 0.0
_SLOW_S = 0.0
_HANG_REPORT = None
_SLOW_REPORT = None
_FAIL_REPORT = None
_FAIL_MESSAGE_CHARS = 600


def _arm_reports(settings: dict, suffix: str) -> None:
    """Open this process's report files and set its limits from ``settings`` (the variables' values, empty when unset)."""
    global _HANG_LIMIT_S, _SLOW_S, _HANG_REPORT, _SLOW_REPORT, _FAIL_REPORT, _faulthandler
    _HANG_LIMIT_S = float(settings.get("OO_TEST_HANG_LIMIT_S") or 0)
    _SLOW_S = float(settings.get("OO_TEST_SLOW_S") or 0)
    if _HANG_LIMIT_S > 0:
        import faulthandler as _faulthandler

        path = (settings.get("OO_TEST_HANG_REPORT") or "test-hang-report.txt") + suffix
        _HANG_REPORT = open(path, "w", encoding="utf-8")  # noqa: SIM115 - held open for the run: faulthandler writes to it
    if _SLOW_S > 0:
        path = (settings.get("OO_TEST_SLOW_REPORT") or "test-slow-report.txt") + suffix
        _SLOW_REPORT = open(path, "w", encoding="utf-8")  # noqa: SIM115 - held open for the run, one line per slow test
    if settings.get("OO_TEST_FAIL_REPORT"):
        _FAIL_REPORT = open(settings["OO_TEST_FAIL_REPORT"] + suffix, "w", encoding="utf-8")  # noqa: SIM115 - one line block per failure


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """Controller side, once per xdist worker it starts: hand the worker the report settings the environment no longer holds."""
    node.workerinput[_REPORT_WORKERINPUT_KEY] = dict(_REPORT_SETTINGS)
    node.workerinput[_REPEAT_WORKERINPUT_KEY] = _REPEAT_RAW


def pytest_configure(config):
    config.addinivalue_line(  # row 1281
        "markers", "allow_real_egress(reason): exempt a test from the outside-connection guard; the reason is required"
    )
    _repeat_for(config)  # row 1102: a bad OO_TEST_REPEAT stops the run before anything is collected
    config.pluginmanager.register(_SuiteDbGuard(), "oo-suite-db-guard")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        config.pluginmanager.register(_DiskWatch(), "oo-disk-watch")
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        _arm_reports(workerinput.get(_REPORT_WORKERINPUT_KEY) or {}, "." + str(workerinput.get("workerid", "gw")))
    elif getattr(config.option, "numprocesses", None) and getattr(config.option, "dist", "no") != "no":
        return  # the controller of an xdist run runs no test; its workers write the reports
    else:
        _arm_reports(_REPORT_SETTINGS, "")


def pytest_runtest_logreport(report):
    if _FAIL_REPORT is None or not report.failed:
        return
    try:
        crash = getattr(report.longrepr, "reprcrash", None)
        where = f"{crash.path}:{crash.lineno}" if crash is not None else "?"
        message = crash.message if crash is not None else str(report.longrepr)
        message = " | ".join(line.strip() for line in message.splitlines() if line.strip())[:_FAIL_MESSAGE_CHARS]
        _FAIL_REPORT.write(f"FAILED ({report.when}) {report.nodeid}\n    at {where}\n    {message}\n")
        _FAIL_REPORT.flush()
    except Exception:  # noqa: BLE001 - a report line is never worth failing the run for
        pass


_HANG_DEADLINE: list[float] = []  # the running test's deadline on the monotonic clock, while one runs


# THE CHECKOUT'S configs/ IS THE SAME AT THE END OF A RUN AS AT ITS START (row 167). The seeder picks its catalogues by
# ``Path.exists()`` on files under configs/, and under ``-n`` every worker reads them while the others run: a test that
# wrote, renamed or removed one there, even for a moment, would change what a test in another process seeds, on some runs
# only. None does today (measured on shard 2 under ``-n 4``); this keeps it so. Every process (the controller and each
# worker) takes the sha256 of every file under configs/ when its session starts and again when it ends, and a difference
# fails the run, naming the files. ``OO_TEST_CONFIGS_GUARD_DIR`` points it at another folder (its own test only).
# A folder RENAMED away and back (row 180: tests/test_config.py did that, and a neighbour worker's child process failed
# to import its stopwords in the window) leaves every file as it was, so the files alone cannot see it: the folder's own
# change time can, since a rename moves it even when the name comes back. Taken on POSIX only: on Windows ``st_ctime`` is
# the creation time, which a rename keeps.
def _configs_root():
    from pathlib import Path

    return Path(os.environ.get("OO_TEST_CONFIGS_GUARD_DIR") or Path(__file__).resolve().parents[1] / "configs")


def _configs_folder_stamp() -> tuple[int, int] | None:
    if os.name == "nt":
        return None
    try:
        st = _configs_root().stat()
    except OSError:
        return None
    return (st.st_ino, st.st_ctime_ns)


def _configs_fingerprint() -> dict[str, str]:
    import hashlib

    root = _configs_root()
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if "__pycache__" in path.parts or not path.is_file():
            continue
        try:
            found[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:  # a file that vanished between the listing and the read is a change, and is reported as one
            found[path.relative_to(root).as_posix()] = f"unreadable: {type(exc).__name__}"
    return found


_CONFIGS_AT_START: list[dict[str, str]] = []
_CONFIGS_FOLDER_AT_START: list[tuple[int, int] | None] = []


def pytest_sessionstart(session):
    _CONFIGS_FOLDER_AT_START[:] = [_configs_folder_stamp()]
    _CONFIGS_AT_START[:] = [_configs_fingerprint()]


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if not _CONFIGS_AT_START:
        return
    start, end = _CONFIGS_AT_START[0], _configs_fingerprint()
    folder_start, folder_end = (_CONFIGS_FOLDER_AT_START or [None])[0], _configs_folder_stamp()
    if start != end:
        changed = sorted(name for name in start.keys() | end.keys() if start.get(name) != end.get(name))
        what = ", ".join(f"{n} ({'added' if n not in start else 'removed' if n not in end else 'changed'})" for n in changed)
    elif folder_start is not None and folder_end is not None and folder_start != folder_end:
        # Same files, but the folder itself was renamed (or replaced, or re-permissioned) and put back (row 180).
        what = "the folder itself was renamed away and back, replaced or re-permissioned (row 180)"
    else:
        return
    message = f"a test changed the checkout's configs/ during this run (row 167): {what}"
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(message, red=True)
    else:
        sys.stderr.write(message + "\n")
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if _HANG_REPORT is None and _SLOW_REPORT is None:
        return (yield)
    import time as _time

    if _HANG_REPORT is not None:
        _HANG_REPORT.seek(0)
        _HANG_REPORT.truncate()
        _HANG_REPORT.write(f"Running (limit {_HANG_LIMIT_S:g} s): {item.nodeid}\n\n")
        _HANG_REPORT.flush()
        _faulthandler.dump_traceback_later(_HANG_LIMIT_S, exit=True, file=_HANG_REPORT)
        _HANG_DEADLINE[:] = [_time.monotonic() + _HANG_LIMIT_S]
    started = _time.monotonic()
    try:
        return (yield)
    finally:
        took = _time.monotonic() - started
        if _HANG_REPORT is not None:
            _HANG_DEADLINE.clear()
            _faulthandler.cancel_dump_traceback_later()
            _HANG_REPORT.seek(0)
            _HANG_REPORT.truncate()  # empty after a test that returned
        if _SLOW_REPORT is not None and took >= _SLOW_S:
            _SLOW_REPORT.write(f"{took:8.1f} s  {item.nodeid}\n")
            _SLOW_REPORT.flush()


@pytest.hookimpl(trylast=True)
def pytest_exception_interact(node, call, report):
    """pytest's own faulthandler plugin cancels THE process's one faulthandler timer whenever a setup or call phase fails (its
    ``pytest_exception_interact``, there for ``--pdb``), which would leave a test that fails and then hangs in its teardown (a fixture
    joining a thread the failure left running) unwatched until the job's cap. This runs after it and re-arms the timer for what is left
    of the test's time."""
    if _HANG_REPORT is None or not _HANG_DEADLINE:
        return
    import time as _time

    _faulthandler.dump_traceback_later(max(1.0, _HANG_DEADLINE[0] - _time.monotonic()), exit=True, file=_HANG_REPORT)


class _WatcherStdin:
    """Row 587: what the uninstall hands its watcher over stdin (the whole plan, one line), kept for the test to read."""

    def __init__(self, seen: dict) -> None:
        self._seen, self.buf, self.closed = seen, b"", False

    def write(self, b: bytes) -> int:
        self.buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        import json as _json

        line = self.buf.split(b"\n", 1)[0]
        self._seen["plan"] = _json.loads(line) if line else None


@pytest.fixture
def watcher_popen(monkeypatch):
    """Replace the uninstall's Popen with a recorder: ``seen["argv"]`` is the command line, ``seen["plan"]`` the plan the
    watcher would have read from stdin. Nothing is started."""
    from src.safety import uninstall as _u

    seen: dict = {}
    real = _u.subprocess.Popen

    class _Proc:
        def __init__(self, argv, **kw) -> None:
            seen["argv"], seen["kw"] = argv, kw
            self.stdin = _WatcherStdin(seen)

        def kill(self) -> None:
            seen["killed"] = True

    def _popen(argv, *a, **kw):
        # only the watcher is recorded; anything else the uninstall runs first (an interpreter probe) runs as it would
        if len(argv) > 2 and os.path.basename(str(argv[2])) == _u.WATCHER_SCRIPT_NAME:
            return _Proc(argv, **kw)
        return real(argv, *a, **kw)

    monkeypatch.setattr(_u.subprocess, "Popen", _popen)
    return seen


# Row 1281: no test may connect outside this machine (tests/real_egress_guard.py says what is allowed and why).
from tests import real_egress_guard as _real_egress_guard  # noqa: E402

_real_egress_guard.install()


@pytest.fixture(autouse=True)
def _no_real_connection_outside_this_machine(request):
    marker = request.node.get_closest_marker(_real_egress_guard.MARKER)
    if marker is not None and not str(marker.kwargs.get("reason", "")).strip():
        pytest.fail(f"@pytest.mark.{_real_egress_guard.MARKER} needs reason=\"...\"", pytrace=False)
    left = _real_egress_guard.begin(request.node.nodeid, allowed=marker is not None)
    if left:
        pytest.fail("a thread or fixture of an earlier test connected outside this machine before this test began: " + _real_egress_guard.describe(left), pytrace=False)
    yield
    hits = _real_egress_guard.end()
    if hits:
        pytest.fail("connected outside this machine: " + _real_egress_guard.describe(hits), pytrace=False)


@pytest.fixture(autouse=True, scope="session")
def _no_real_connection_after_the_last_test():
    yield
    left = _real_egress_guard.leftover()
    if left:
        pytest.fail("connected outside this machine after the last test: " + _real_egress_guard.describe(left), pytrace=False)
