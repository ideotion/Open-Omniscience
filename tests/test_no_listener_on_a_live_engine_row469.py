"""Row 469: no SQLAlchemy listener is added to an engine, pool or session factory once other threads may be using it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

SQLAlchemy keeps listeners in deques and walks them with no lock. An ``event.listen`` (or ``event.remove``) onto a target another
thread is dispatching on raises "deque mutated during iteration" IN THAT THREAD, so its write or read fails on a listener it never
asked for. Row 468 found it in the re-index page cache, row 469 in the status probe's dispose hook and the slow-query timers.

The rule this file enforces from source: a registration is either at MODULE level (it runs at import) or inside one of the
functions listed below, each of which is only ever called on a target nobody else holds yet (an engine it has just built, a pool
in its own constructor, the app engine before ``src.database.session`` finishes importing) or on a per-thread session. A new
registration inside any other function fails here; to add one, register at import instead (or through
``src.database.dispose_hooks`` for a dispose), or prove the target cannot be live and list it with that reason.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"

# (path under src/, enclosing function or Class.method) -> why the target cannot be live when it runs.
_ALLOWED: dict[tuple[str, str], str] = {
    ("analytics/poll_cache.py", "_one_bounded_read_at_a_time"): "the alert refresh thread's own Session instance, used by that one thread (row 789)",
    ("analytics/golden_output.py", "run_pass"): "an engine this function creates, on a temporary store, before its first use",
    ("backup/sample_check.py", "Scratch.__init__"): "an engine this function creates, in memory, before its first use (row 1085)",
    ("analytics/reindex_cache.py", "_PoolHooks.__init__"): "the Pool CLASS, from the module-level _HOOKS at import (session.py imports it first)",
    ("database/after_shutdown.py", "install"): "the Engine CLASS, called once at src.database.session import, before its engine",
    ("database/damage.py", "attach"): "called on the app engine during session.py import and on engines read_snapshot/versioned build",
    ("database/file_identity.py", "attach"): "called by versioned/store.py on the engine it has just built",
    ("database/fts_norm.py", "install_pool_hook"): "the Pool CLASS, called at this module's import, before session.py builds an engine",
    ("database/library_generation.py", "attach"): "called on the app engine during session.py import and on a just-built read engine",
    ("database/maintenance.py", "statement_deadline"): "a single Session instance, used by the one thread that holds it",
    ("database/pool_reserve.py", "ReservingQueuePool.__init__"): "the pool's own constructor: nothing holds it yet",
    ("database/pool_watch.py", "register"): "called on the app engine during session.py import and on a just-built read engine",
    ("database/read_snapshot.py", "_build_read_engine"): "the engine this function has just created",
    ("database/read_snapshot.py", "_count_open"): "called by _build_read_engine alone, on the engine it has just created",
    ("database/writer.py", "register_write_gate"): "the app's session factory and the Engine CLASS, during session.py import",
    ("monitoring/live_stats.py", "register"): "the app's session factory, during session.py import (R1256); later calls are no-ops",
    ("monitoring/slowquery.py", "install"): "called on the app engine during session.py import (row 469); later calls are no-ops",
    ("testing/corpus_gen.py", "_build_engine"): "the engine this function has just created",
    ("testing/scale_bench.py", "_bench_engine"): "the engine this function has just created",
    ("versioned/store.py", "_build_engine"): "the engine this function has just created",
}


def _registrations() -> list[tuple[str, str, int, str]]:
    """Every event.listen / event.remove / listens_for inside a function: (path, function, line, kind)."""
    found: list[tuple[str, str, int, str]] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def visit(node: ast.AST, scope: list[str], in_function: bool, rel: str = rel) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    # Decorators run in the ENCLOSING scope (at import for a module-level function); the body runs when called.
                    holder = ast.Module(body=[ast.Expr(d) for d in child.decorator_list], type_ignores=[])
                    visit(holder, scope, in_function)
                    inner = scope if in_function else [*scope, child.name]
                    visit(ast.Module(body=child.body, type_ignores=[]), inner, True)
                    continue
                if isinstance(child, ast.ClassDef):
                    visit(child, scope if in_function else [*scope, child.name], in_function)
                    continue
                if (
                    in_function
                    and isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in ("listen", "remove", "listens_for")
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id == "event"
                ):
                    found.append((rel, ".".join(scope), child.lineno, child.func.attr))
                visit(child, scope, in_function)

        visit(tree, [], False)
    return found


def test_no_listener_is_registered_inside_an_unlisted_function():
    bad = [f"src/{rel}:{line} {func} ({kind})" for rel, func, line, kind in _registrations() if (rel, func) not in _ALLOWED]
    assert not bad, (
        "a listener registered at runtime can land on an engine or pool another thread is dispatching on and fail that thread "
        "(rows 468/469). Register at import, or through src.database.dispose_hooks, or list the function with its reason:\n"
        + "\n".join(bad)
    )


def test_every_listed_function_still_registers_something():
    """A stale entry is a hole: a function renamed and re-used later would pass unseen."""
    seen = {(rel, func) for rel, func, _line, _kind in _registrations()}
    assert not set(_ALLOWED) - seen, sorted(set(_ALLOWED) - seen)


def test_nothing_is_removed_from_an_engine_or_pool():
    removes = [(rel, func) for rel, func, _line, kind in _registrations() if kind == "remove"]
    # Both are removals from a single Session instance that one thread holds, never from an engine or a pool.
    assert removes == [
        ("analytics/poll_cache.py", "_one_bounded_read_at_a_time"),
        ("database/maintenance.py", "statement_deadline"),
    ], removes


def test_the_guard_sees_a_runtime_registration(tmp_path, monkeypatch):
    """The scanner itself: a listen inside a function is found, one at module level is not."""
    pkg = tmp_path / "src"
    pkg.mkdir()
    (pkg / "probe.py").write_text(
        "from sqlalchemy import event\n"
        "event.listen(object, 'x', print)\n"
        "def later(engine):\n"
        "    event.listen(engine, 'checkout', print)\n"
        "    @event.listens_for(engine, 'checkin')\n"
        "    def _f(*a):\n"
        "        pass\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "_SRC", pkg)
    got = sorted((rel, func, kind) for rel, func, _line, kind in _registrations())
    assert got == [("probe.py", "later", "listen"), ("probe.py", "later", "listens_for")], got


def test_the_dispose_hook_and_slow_query_timers_are_in_place_before_use():
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    import src.database.session as app_session
    from src.api import insights
    from src.database import dispose_hooks
    from src.monitoring import slowquery

    assert event.contains(Engine, "engine_disposed", dispose_hooks._dispatch)
    assert insights._close_probe_on_engine_disposed in dispose_hooks._CALLBACKS
    assert slowquery._installed, "session.py installs the slow-query timers on its engine as it builds it"
    src = (_SRC / "database" / "session.py").read_text(encoding="utf-8")
    assert src.index("dispose_hooks as _dispose_hooks") < src.index("create_engine("), "the class-level hook precedes every engine"
    assert app_session._slowquery is slowquery
